FROM ghcr.io/astral-sh/uv:debian-slim as builder

ENV PATH=/root/.local/bin:$PATH
ENV UV_PYTHON=3.13
ENV UV_CACHE_DIR=/tmp/uv-cache

RUN apt-get update && apt-get -y install --no-install-recommends \
	build-essential \
	swig \
	git \
	ca-certificates \
	&& rm -rf /var/lib/apt/lists/* \
	&& apt-get clean

# the pip lgpio wheel links against the shared lib from this build
RUN git clone --depth 1 https://github.com/joan2937/lg /tmp/lg && \
	cd /tmp/lg && git fetch --depth 1 origin bcccd782eceedc5b278b3056ea81d5fbbb89c489 && \
	git checkout FETCH_HEAD && make && make install && \
	rm -rf /tmp/lg

WORKDIR /app/openshelf_hardware
# Install third-party dependencies before copying application source so code-only
# edits reuse the entire compiled venv layer both at build time and on device pulls.
COPY openshelf_hardware/pyproject.toml openshelf_hardware/uv.lock ./
COPY openshelf_hardware/packages/hardware/pyproject.toml packages/hardware/
COPY openshelf_hardware/packages/openshelf_os/pyproject.toml packages/openshelf_os/
COPY openshelf_hardware/packages/openshelf_os_server/pyproject.toml packages/openshelf_os_server/

# Install exactly what uv.lock pins for every workspace member. A bare `uv sync`
# resolves only the root project, and the `uv pip install -e` follow-up then picked
# the newest release of each member dependency, so images shipped versions the lock
# never recorded (PyJWT 2.13 against a lock pinning 2.10).
#
# Ship bytecode: without it every new container compiles ~2,800 modules on its first
# start (about 26s of a 39s import on a Pi 4), and each deploy recreates the container.
# UV_COMPILE_BYTECODE covers site-packages; the editable workspace members are
# compiled separately below.
RUN UV_COMPILE_BYTECODE=1 uv sync --frozen --all-packages --no-group dev --no-install-workspace \
	&& rm -rf "$UV_CACHE_DIR"

FROM ghcr.io/astral-sh/uv:debian-slim as runtime

ENV PATH=/root/.local/bin:$PATH
ENV UV_PYTHON=3.13
ENV UV_CACHE_DIR=/tmp/uv-cache

RUN apt-get update && apt-get -y install --no-install-recommends \
	libglib2.0-0 \
	libusb-1.0-0 \
	network-manager \
	cups-bsd \
	cups-daemon \
	ca-certificates \
	curl \
	&& rm -rf /var/lib/apt/lists/* \
	&& apt-get clean

# the venv runs on the uv-managed CPython; provision the same interpreter
RUN uv python install 3.13

# the compiled lgpio extension links against this shared lib
COPY --from=builder /usr/local/lib/liblgpio.so.1 /usr/local/lib/
RUN ldconfig

# Keep the large third-party venv in its own layer so code-only patches ship only
# the tiny workspace source + editable metadata layer.
WORKDIR /app/openshelf_hardware
COPY --from=builder /app/openshelf_hardware/.venv /app/openshelf_hardware/.venv

WORKDIR /app
COPY openshelf_hardware/ /app/openshelf_hardware/
WORKDIR /app/openshelf_hardware

RUN uv sync --frozen --all-packages --no-group dev \
	&& .venv/bin/python -m compileall -q -j0 packages \
	&& rm -rf "$UV_CACHE_DIR"

WORKDIR /app
RUN mkdir -p /app/openshelf_hardware/data && \
	chmod -R 777 /app/openshelf_hardware/data

EXPOSE 8000
RUN chmod +x /app/openshelf_hardware/packages/openshelf_os_server/entrypoint.sh

ARG OPSHELF_GIT_SHA=unknown
LABEL org.opshelf.git-sha="${OPSHELF_GIT_SHA}"

ENTRYPOINT ["/bin/sh", "/app/openshelf_hardware/packages/openshelf_os_server/entrypoint.sh"]
