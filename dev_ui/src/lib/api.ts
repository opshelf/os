import {
	developerPin,
	getAccessToken,
	HANDOFF_SESSION_EXPIRED_MESSAGE,
	isHandoffSession,
	loginAsDeveloper,
	logout,
	refreshAccessToken
} from './auth';
import { shouldTreatUnauthorizedAsHandoffExpired } from './handoff.ts';
import { errorText, t } from './i18n.svelte';
import { motorHomePath, motorMoveBody, type ExtendedToolOption } from './motor-order';
import { postToast } from './toasts';

export function getApiBase(): string {
	const override = import.meta.env.VITE_API_BASE_URL;

	if (override !== undefined && override !== '') {
		return override.endsWith('/') ? override.slice(0, -1) : override;
	}

	const fromPath = location.pathname.match(/^\/([0-9a-f]{8})(\/|$)/);
	const id = fromPath?.[1] ?? sessionStorage.getItem('deviceId') ?? '';

	if (/^[0-9a-f]{8}$/.test(id) === true) {
		return `${location.origin}/${id}/api`;
	}

	return `http://${location.hostname}:8000/api`;
}

export function buildApiUrl(path: string): string {
	const base = getApiBase();
	const normalisedPath = path.startsWith('/') ? path : `/${path}`;
	return `${base}${normalisedPath}`;
}

export function buildAuthenticatedUrl(path: string): string {
	const url = buildApiUrl(path);
	const token = getAccessToken();

	if (token === null) {
		return url;
	}

	const separator = url.includes('?') ? '&' : '?';
	return `${url}${separator}token=${encodeURIComponent(token)}`;
}

export function buildAuthenticatedWsUrl(path: string): string {
	const url = buildApiUrl(path)
		.replace(/^http:/, 'ws:')
		.replace(/^https:/, 'wss:');
	const token = getAccessToken();

	if (token === null) {
		return url;
	}

	const separator = url.includes('?') ? '&' : '?';
	return `${url}${separator}token=${encodeURIComponent(token)}`;
}

export type ApiErrorDetail = {
	message?: string;
	code?: string;
	params?: Record<string, string | number>;
	needs_home?: boolean;
	needs_home_axes?: string[];
	active_sources?: string[];
	reason?: string;
	warnings?: string[];
	correlation_id?: string;
	permission?: string;
};

export class ApiError extends Error {
	status: number;
	detail?: ApiErrorDetail;

	constructor(message: string, status: number, detail?: ApiErrorDetail) {
		super(message);
		this.name = 'ApiError';
		this.status = status;
		this.detail = detail;
	}
}

export async function apiFetch<T = unknown>(path: string, init?: RequestInit): Promise<T> {
	const token = getAccessToken();

	const headers = new Headers(init?.headers);
	if (token !== null) {
		headers.set('Authorization', `Bearer ${token}`);
	}

	let response: Response;
	try {
		response = await fetch(buildApiUrl(path), {
			...init,
			headers
		});
	} catch {
		throw new ApiError(API_UNREACHABLE_MESSAGE, 0);
	}

	if (response.status === 401) {
		try {
			await refreshAccessToken();
		} catch {
			const hostname = typeof location !== 'undefined' ? location.hostname : '';
			if (
				shouldTreatUnauthorizedAsHandoffExpired({
					hasHandoffSession: isHandoffSession(),
					hasDeveloperPin: developerPin() !== null,
					hostname
				}) === true
			) {
				if (token !== null && getAccessToken() === token) {
					logout();
				}
				const message = t(HANDOFF_SESSION_EXPIRED_MESSAGE);
				postToast('error', message);
				throw new ApiError(message, 401);
			}
			await loginAsDeveloper();
		}
		return apiFetch<T>(path, init);
	}

	if (response.ok === false) {
		const { message, detail } = await readErrorDetail(response);
		throw new ApiError(message, response.status, detail);
	}

	if (response.status === 204) {
		return undefined as T;
	}

	const text = await response.text();
	if (text.length === 0) {
		return undefined as T;
	}

	try {
		return JSON.parse(text) as T;
	} catch {
		throw new Error(API_NOT_JSON_MESSAGE);
	}
}

export const API_UNREACHABLE_MESSAGE = 'The device API did not answer. Check that the device is online.';
export const API_NOT_JSON_MESSAGE = 'The device API sent a response that is not JSON.';

// The needs-home reason stays raw in server state (recovery reads motor ids out of it), so the
// banner is fixed copy.
export const HOME_REQUIRED_MESSAGE = 'Home the robot before calibration movement.';

/** The sentence of a failed robot event or command result. */
export function formatFailure(data: Record<string, unknown>): string {
	return typeof data.error === 'string' ? data.error : 'The robot command failed.';
}

/** The cause code of a failed robot event or command result, when the server sent one. */
export function formatFailureCode(data: Record<string, unknown>): string | undefined {
	// `code` classifies the failure for recovery; `fault_code` names the cause the
	// sentence describes, so it wins when both are present.
	const code = data.fault_code ?? data.code;
	return typeof code === 'string' ? code : undefined;
}

/** The sentence of a failed laser auto calibration. */
export function formatLaserFailure(snapshot: LaserAutoCalibrationSnapshot): string {
	return snapshot.error ?? 'The laser auto calibration failed.';
}

function unreachableMessage(status: number): string {
	if (status === 502) {
		return t('The device or its API is unreachable.');
	}
	if (status === 503) {
		return t('The device API is not available.');
	}
	if (status === 504) {
		return t('The connection to the device dropped.');
	}
	return t('The request failed with status {status}.', { status });
}

async function readErrorDetail(
	response: Response
): Promise<{ message: string; detail?: ApiErrorDetail }> {
	const fallback = unreachableMessage(response.status);
	const contentType = response.headers.get('content-type') ?? '';
	let text = '';

	try {
		text = await response.text();
	} catch {
		return { message: fallback };
	}

	if (text.length === 0) {
		return { message: fallback };
	}

	if (contentType.includes('text/html') === true) {
		return { message: fallback };
	}

	try {
		const payload = JSON.parse(text);
		if (payload && typeof payload === 'object') {
			if ('detail' in payload) {
				const detail = (payload as { detail?: unknown }).detail;
				if (typeof detail === 'string') {
					return { message: detail, detail: { message: detail } };
				}
				if (detail && typeof detail === 'object') {
					const detailObject = detail as ApiErrorDetail;
					const message = typeof detailObject.message === 'string' ? detailObject.message : fallback;
					return {
						message: errorText(detailObject.code, message, detailObject.params),
						detail: detailObject
					};
				}
			}
		}
	} catch {
		// A relay or proxy answered with its own text, not the device API.
	}

	return { message: fallback };
}

import { inferVocabularyFromGrid, setActiveVocabulary, toDeviceSide } from './side';

export type StorageModuleSide = 'front_module' | 'back_module';

export interface Position {
	x: number;
	y: number;
	z_offset: number;
	slide_extension: number;
	warnings?: string[];
}

export interface CalibrationStatus {
	needs_home: boolean;
	needs_home_reason?: string | null;
	needs_home_axes?: string[];
}

export interface StorageGrid {
	front_module: Shelf[];
	back_module: Shelf[];
}

export interface Shelf {
	shelf_idx: number;
	cells: Cell[];
	divider_width: number;
}

export interface Cell {
	cell_idx: number;
	status: string;
	item: unknown | null;
	calibration_point: CalibrationPoint | null;
	dimensions: Dimensions;
	is_manual?: boolean;
	empty: boolean;
}

export interface CalibrationPoint {
	x: number;
	y: number;
	s: number;
	z_offset: number;
}

export interface Dimensions {
	length: number;
	width: number;
	height: number;
}

export async function getStorageGrid(): Promise<StorageGrid> {
	const timestamp = Date.now();
	const raw = await apiFetch<Record<string, Shelf[] | undefined>>(`/storage/grid?_t=${timestamp}`);
	const inferred = inferVocabularyFromGrid(raw);
	if (inferred !== null) {
		setActiveVocabulary(inferred);
	}
	// The grid's module keys follow the device vocabulary (v4: left_module /
	// right_module, v5: front_module / back_module); normalize to the canonical shape.
	return {
		front_module: raw.front_module ?? raw.left_module ?? [],
		back_module: raw.back_module ?? raw.right_module ?? []
	};
}

export async function addShelf(side: StorageModuleSide): Promise<{ success: boolean }> {
	const params = new URLSearchParams({ side: toDeviceSide(side) });
	return apiFetch<{ success: boolean }>(`/storage/grid/shelf?${params}`, {
		method: 'POST'
	});
}

export async function addCell(side: StorageModuleSide, shelfIdx: number): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/grid/cell?${params}`, {
		method: 'POST'
	});
}

export async function deleteShelf(side: StorageModuleSide, shelfIdx: number): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/grid/shelf?${params}`, {
		method: 'DELETE'
	});
}

export async function deleteCell(side: StorageModuleSide, shelfIdx: number, cellIdx: number): Promise<{ success: boolean }> {
	const params = new URLSearchParams({ side: toDeviceSide(side), shelf_idx: String(shelfIdx), cell_idx: String(cellIdx) });
	return apiFetch<{ success: boolean }>(`/storage/grid/cell?${params}`, {
		method: 'DELETE'
	});
}

export interface GridCellUpdate {
	x?: number;
	y?: number;
	z_offset?: number;
	status?: string;
	is_manual?: boolean;
	dimensions?: Dimensions;
}

export interface GridCellBatchItem extends GridCellUpdate {
	shelf_idx: number;
	cell_idx: number;
}

export interface GridCellsBatch {
	cells: GridCellBatchItem[];
}

export async function updateGridCells(
	side: StorageModuleSide,
	payload: GridCellsBatch
): Promise<{ success: boolean }> {
	const params = new URLSearchParams({ side: toDeviceSide(side) });
	return apiFetch<{ success: boolean }>(`/storage/grid/cells?${params}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(payload)
	});
}

export interface CompartmentLayout {
	rows: number;
	columns: number;
}

// A cell's bin type: regular cells take one item each; Labware cells store one cherry picker
// rack each, and only racks; Empty cells stay vacant (the cherry picker's shelf). A multi-item
// bin's home is a regular cell.
export interface CellLocation {
	// The side arrives in the device vocabulary; compare via sideIndex().
	side: string;
	shelf_idx: number;
	cell_idx: number;
}

export interface StorageBin {
	id: number;
	barcode: string;
	home_location: CellLocation;
	max_items: number;
	compartment_layout: CompartmentLayout | null;
	status: string;
	active: boolean;
	item_count: number;
}

export interface BinList {
	bins: StorageBin[];
	// cells of bin type Empty, kept vacant with no item and no bin of their own
	empty_cells: CellLocation[];
	// cells of bin type Labware, each storing one cherry picker rack and only a rack
	labware_cells: CellLocation[];
}

export async function getBins(): Promise<BinList> {
	return apiFetch<BinList>('/storage/bins');
}

// Set a cell's bin type to Empty, or with empty false back to Regular.
export async function setCellEmpty(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number,
	empty: boolean
): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx),
		cell_idx: String(cellIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/cells/empty?${params}`, {
		method: empty ? 'POST' : 'DELETE'
	});
}

// Set a cell's bin type to Labware, or with labware false back to Regular.
export async function setCellLabware(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number,
	labware: boolean
): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx),
		cell_idx: String(cellIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/cells/labware?${params}`, {
		method: labware ? 'POST' : 'DELETE'
	});
}

export async function updateTrayLayout(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number,
	payload: CompartmentLayout
): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx),
		cell_idx: String(cellIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/bins/tray-layout?${params}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(payload)
	});
}

export async function assignTray(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number,
	payload: { barcode: string } & CompartmentLayout
): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx),
		cell_idx: String(cellIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/bins/tray?${params}`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(payload)
	});
}

export async function unassignTray(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number
): Promise<{ success: boolean }> {
	const params = new URLSearchParams({
		side: toDeviceSide(side),
		shelf_idx: String(shelfIdx),
		cell_idx: String(cellIdx)
	});
	return apiFetch<{ success: boolean }>(`/storage/bins/tray?${params}`, {
		method: 'DELETE'
	});
}

export async function getCalibrationStatus(): Promise<CalibrationStatus> {
	return apiFetch<CalibrationStatus>('/calibration/status');
}

export async function homeToolMotors(): Promise<CalibrationStatus> {
	return apiFetch<CalibrationStatus>('/calibration/home_tool_motors', {
		method: 'POST'
	});
}

export async function moveToCell(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number
): Promise<Position> {
	return apiFetch<Position>('/calibration/move', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			side: toDeviceSide(side),
			shelf_idx: shelfIdx,
			cell_idx: cellIdx
		})
	});
}

export async function jogAxis(axis: 'x' | 'y' | 'z' | 'stage', delta: number): Promise<Position> {
	return apiFetch<Position>('/calibration/jog', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ axis, delta })
	});
}

export async function testGripper(side: StorageModuleSide, shelfIdx: number, cellIdx: number): Promise<void> {
	await apiFetch('/calibration/test', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			side: toDeviceSide(side),
			shelf_idx: shelfIdx,
			cell_idx: cellIdx
		})
	});
}

export async function runCalibrationQuickTest(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number
): Promise<void> {
	await testGripper(side, shelfIdx, cellIdx);
}

export async function runCalibrationCycleTest(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number
): Promise<void> {
	await apiFetch('/calibration/test/cycle', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			side: toDeviceSide(side),
			shelf_idx: shelfIdx,
			cell_idx: cellIdx
		})
	});
}

export type CalibrationTestQueueCell = { shelf_idx: number; cell_idx: number };

export type CalibrationTestQueueSnapshot = {
	state: 'idle' | 'running' | 'completed' | 'failed' | 'cancelled';
	job_id: string | null;
	side: string | null;
	mode: 'quick' | 'cycle' | null;
	total: number;
	completed: number;
	current: CalibrationTestQueueCell | null;
	failed: CalibrationTestQueueCell | null;
	error: string | null;
	code: string | null;
	correlation_id: string | null;
	started_at: string | null;
	updated_at: string | null;
};

export async function startCalibrationTestQueue(
	side: StorageModuleSide,
	mode: 'quick' | 'cycle',
	cells: CalibrationTestQueueCell[]
): Promise<CalibrationTestQueueSnapshot> {
	return apiFetch<CalibrationTestQueueSnapshot>('/calibration/test/queue', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ side: toDeviceSide(side), mode, cells })
	});
}

export async function getCalibrationTestQueue(): Promise<CalibrationTestQueueSnapshot> {
	return apiFetch<CalibrationTestQueueSnapshot>('/calibration/test/queue');
}

export async function abortCalibrationTestQueue(): Promise<CalibrationTestQueueSnapshot> {
	return apiFetch<CalibrationTestQueueSnapshot>('/calibration/test/queue/abort', { method: 'POST' });
}

export type CycleTestMode =
	| 'retrieve_store'
	| 'store_retrieve'
	| 'store_only'
	| 'retrieve_only'
	| 'quick'
	| 'motion';

export type CycleTestMotor = 'x_axis' | 'y_axis' | 'rotate' | 'door';

export type CycleTestConfig = {
	mode: CycleTestMode;
	target: string | null;
	start: string | null;
	skip: string | null;
	shuffle: boolean;
	loop: number | null;
	step: boolean;
	// Motion mode only; the API cycles every motor when it is left out.
	motors?: CycleTestMotor[];
};

export type CycleTestCellResult = {
	cell: string;
	barcode: string | null;
	steps: Record<string, boolean>;
	passed: boolean;
	error: string | null;
	code: string | null;
	correlation_id: string | null;
	duration_s: number;
};

export type CycleTestSnapshot = {
	state: 'idle' | 'running' | 'paused' | 'completed' | 'failed' | 'cancelled';
	run_id: string | null;
	config: CycleTestConfig | null;
	loop: number;
	loops_passed: number;
	cycles: number;
	failures: number;
	cycle_avg_s: number | null;
	elapsed_s: number;
	aborting: boolean;
	total: number;
	current: string | null;
	results: CycleTestCellResult[];
	unsized_cells: string[];
	hardware_fault: string | null;
	error: string | null;
	code: string | null;
	correlation_id: string | null;
	log: string[];
	started_by: string | null;
	started_at: string | null;
	updated_at: string | null;
};

export async function startCycleTest(config: CycleTestConfig): Promise<CycleTestSnapshot> {
	return apiFetch<CycleTestSnapshot>('/calibration/cycle-test', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(config)
	});
}

export async function getCycleTest(): Promise<CycleTestSnapshot> {
	return apiFetch<CycleTestSnapshot>('/calibration/cycle-test');
}

export async function continueCycleTest(): Promise<CycleTestSnapshot> {
	return apiFetch<CycleTestSnapshot>('/calibration/cycle-test/continue', {
		method: 'POST'
	});
}

export async function abortCycleTest(): Promise<CycleTestSnapshot> {
	return apiFetch<CycleTestSnapshot>('/calibration/cycle-test/abort', {
		method: 'POST'
	});
}

export type RobotCommandReceipt = {
	message: string;
	command_id: string;
	status: string;
};

export async function storeItem(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number,
	item: Record<string, unknown>
): Promise<RobotCommandReceipt> {
	return apiFetch<RobotCommandReceipt>('/robot/commands', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			command: 'store_item',
			item: {
				...item,
				location: {
					side: toDeviceSide(side),
					shelf_idx: shelfIdx,
					cell_idx: cellIdx
				}
			}
		})
	});
}

export async function retrieveItem(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number
): Promise<RobotCommandReceipt> {
	return apiFetch<RobotCommandReceipt>('/robot/commands', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			command: 'retrieve_item',
			location: {
				side: toDeviceSide(side),
				shelf_idx: shelfIdx,
				cell_idx: cellIdx
			}
		})
	});
}

// Homes the whole machine through the command queue, which also clears a needs-home flag that
// names no motors.
export async function homeRobot(): Promise<RobotCommandReceipt> {
	return apiFetch<RobotCommandReceipt>('/robot/commands', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ command: 'home' })
	});
}

export async function saveCalibration(
	side: StorageModuleSide,
	shelfIdx: number,
	cellIdx: number,
	x: number,
	y: number,
	zOffset: number,
	status?: string,
	isManual?: boolean
): Promise<void> {
	const payload: Record<string, unknown> = {
		side: toDeviceSide(side),
		shelf_idx: shelfIdx,
		cell_idx: cellIdx,
		x,
		y,
		z_offset: zOffset
	};

	if (status !== undefined) {
		payload.status = status;
	}

	if (isManual !== undefined) {
		payload.is_manual = isManual;
	}

	await apiFetch('/calibration/save', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(payload)
	});
}

export interface CalibrationScanBounds {
	x_min: number;
	x_max: number;
	y_min: number;
	y_max: number;
}

export interface LaserAutoCalibrationShelfEdge {
		// The side arrives in the device vocabulary; compare via sideIndex().
		side: string;
	x_mm: number;
	y_mm: number;
	// 0: the probe rows found no hole on this shelf, so the fine pass skips it.
	candidate_count?: number | null;
}

export interface LaserAutoCalibrationCandidate {
		// The side arrives in the device vocabulary; compare via sideIndex().
		side: string;
	shelf_idx: number | null;
	x_min: number;
	x_max: number;
	y_min: number;
	y_max: number;
	row_count: number;
	wall_depth_mm: number | null;
	wall_sample_count: number;
}

export interface LaserAutoCalibrationCell {
		// The side arrives in the device vocabulary; compare via sideIndex().
		side: string;
	shelf_idx: number;
	cell_idx: number;
	tool_x_mm: number;
	tool_y_mm: number;
	center_x_mm: number;
	center_y_mm: number;
	width_mm: number;
	height_mm: number;
	wall_depth_mm: number | null;
}

export interface GripperOpenPositionSample {
	// The side arrives in the device vocabulary; compare via sideIndex().
	side: string;
	shelf_idx: number;
	cell_idx: number;
	z_offset_mm: number;
	positions: number[];
	states: string[];
	stop_position: number | null;
	verify_state: string | null;
	verified: boolean;
}

export interface GripperOpenPositionResult {
	previous_open_position: number;
	open_position: number | null;
	applied: boolean;
	samples: GripperOpenPositionSample[];
	skipped: string[];
}

export async function calibrateGripperOpenPosition(side?: StorageModuleSide): Promise<GripperOpenPositionResult> {
	return apiFetch<GripperOpenPositionResult>('/calibration/gripper/open-position', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(side === undefined ? {} : { side: toDeviceSide(side) })
	});
}

export interface LaserAutoCalibrationRequest {
	mode: 'all' | 'both' | 'side' | 'shelf' | 'cell';
	side?: StorageModuleSide;
	shelf_idx?: number;
	cell_idx?: number;
	include_gripper_calibration?: boolean;
}

// The per-side snapshot fields followed the device vocabulary until the
// module-side rename (v4 devices speak left_*/right_*); alias the legacy
// names so one build reads both.
const LEGACY_SNAPSHOT_SIDE_FIELDS: Record<string, string> = {
	left_scouted_shelf_count: 'front_scouted_shelf_count',
	right_scouted_shelf_count: 'back_scouted_shelf_count',
	left_candidate_count: 'front_candidate_count',
	right_candidate_count: 'back_candidate_count',
	left_detected_cell_count: 'front_detected_cell_count',
	right_detected_cell_count: 'back_detected_cell_count'
};

export function normalizeLaserAutoCalibrationSnapshot(raw: Record<string, unknown>): LaserAutoCalibrationSnapshot {
	const normalized: Record<string, unknown> = { ...raw };
	for (const [legacy, canonical] of Object.entries(LEGACY_SNAPSHOT_SIDE_FIELDS)) {
		if (normalized[canonical] === undefined && normalized[legacy] !== undefined) {
			normalized[canonical] = normalized[legacy];
		}
	}
	return normalized as unknown as LaserAutoCalibrationSnapshot;
}

export interface LaserAutoCalibrationCellRef {
	shelf_idx: number;
	cell_idx: number;
}

// What a full-side apply did on one side; informational, nothing waits on it.
export interface LaserAutoCalibrationSideChangeReport {
	// The side arrives in the device vocabulary; compare via sideIndex().
	side: string;
	cell_count: number;
	// True when the scan added, missed or moved more than a few cells: sizes, occupancy and
	// the side's item locations were reset.
	layout_changed: boolean;
	cleared_item_location_count: number;
	cleared_bin_count: number;
	new_cells: LaserAutoCalibrationCellRef[];
	removed_cells: LaserAutoCalibrationCellRef[];
	// Not found but kept: an item or a bin's home is there.
	kept_cells: LaserAutoCalibrationCellRef[];
	// Stored at the z travel limit, still in service.
	clamped_cells: (LaserAutoCalibrationCellRef & { shortfall_mm: number })[];
	estimated_depth_cells: LaserAutoCalibrationCellRef[];
}

export type TrayDimensionsAxis = 'width' | 'height' | 'length';

// What the tray dimensions stage measured on one shelf and which axes it wrote into the cells.
export interface TrayDimensionsRow {
	// The side arrives in the device vocabulary; compare via sideIndex().
	side: string;
	shelf_idx: number;
	analysis_shelf_idx: number;
	tray_count: number;
	face_span_mm: number | null;
	pitch_mm: number | null;
	width_mm: number | null;
	height_pitch_mm: number | null;
	height_mm: number | null;
	height_source: 'measured' | 'manual' | 'not_measured';
	step_mm: number | null;
	step_spread_mm: number | null;
	step_count: number;
	outer_depth_mm: number | null;
	raw_length_mm: number | null;
	length_mm: number | null;
	// Axes written into the shelf's cells; the others kept their stored values.
	applied: TrayDimensionsAxis[];
	// Machine codes; a few carry a count as "code=N".
	flags: string[];
}

export interface LaserAutoCalibrationSnapshot {
	state: 'idle' | 'starting' | 'running' | 'applying' | 'completed' | 'failed' | 'cancelled';
	session_id: string | null;
	run_id: string | null;
	requested_scope?: LaserAutoCalibrationRequest;
	// The side arrives in the device vocabulary; compare via sideIndex().
	current_side: string | null;
	current_stage: string | null;
	bounds: CalibrationScanBounds | null;
	started_at: string | null;
	updated_at: string | null;
	scouted_shelf_count: number;
	front_scouted_shelf_count: number;
	back_scouted_shelf_count: number;
	candidate_count: number;
	front_candidate_count: number;
	back_candidate_count: number;
	detected_cell_count: number;
	front_detected_cell_count: number;
	back_detected_cell_count: number;
	shelf_edges: LaserAutoCalibrationShelfEdge[];
	shelf_candidates: LaserAutoCalibrationCandidate[];
	detected_cells: LaserAutoCalibrationCell[];
	gripper_open_position?: GripperOpenPositionResult | null;
	// Absent on devices that predate it.
	change_report?: { sides: LaserAutoCalibrationSideChangeReport[] } | null;
	// Absent on devices that predate it.
	tray_dimensions?: TrayDimensionsRow[] | null;
	error: string | null;
	error_detail?: {
		phase: string | null;
		correlation_id: string | null;
	} | null;
}

export function buildLaserAutoCalibrationStreamUrl(
	request: LaserAutoCalibrationRequest = { mode: 'all' },
	options: { subscribeOnly?: boolean } = {}
): string {
	const url = new URL(buildAuthenticatedUrl('/calibration/laser/stream'));
	if (options.subscribeOnly === true) {
		url.searchParams.set('subscribe_only', 'true');
	}

	if (request.include_gripper_calibration === true) {
		url.searchParams.set('include_gripper_calibration', 'true');
	}

	if (request.mode === 'both') {
		url.searchParams.set('mode', 'both');
		return url.toString();
	}

	if (request.mode === 'all') {
		return url.toString();
	}

	// The echoed scope in a snapshot spells absent selectors as null, so guard
	// against null as well as undefined or they would reach the api as the
	// literal string "null" and be rejected with 422.
	if (request.side != null) {
		url.searchParams.set('side', toDeviceSide(request.side));
	}

	if (request.shelf_idx != null) {
		url.searchParams.set('shelf_idx', String(request.shelf_idx));
	}

	if (request.cell_idx != null) {
		url.searchParams.set('cell_idx', String(request.cell_idx));
	}

	return url.toString();
}

export async function getLaserAutoCalibrationStreamError(
	request: LaserAutoCalibrationRequest,
	options: { subscribeOnly?: boolean; reportNetworkFailure?: boolean } = {}
): Promise<ApiError | null> {
	const url = buildLaserAutoCalibrationStreamUrl(request, options);

	let response: Response;
	try {
		response = await fetch(url, {
			headers: { Accept: 'text/event-stream' }
		});
	} catch {
		return options.reportNetworkFailure === true ? new ApiError(API_UNREACHABLE_MESSAGE, 0) : null;
	}

	if (response.ok === true) {
		await response.body?.cancel();
		return null;
	}

	const { message, detail } = await readErrorDetail(response);
	return new ApiError(message, response.status, detail);
}

export async function getLaserAutoCalibrationStatus(): Promise<LaserAutoCalibrationSnapshot> {
	return normalizeLaserAutoCalibrationSnapshot(await apiFetch<Record<string, unknown>>('/calibration/laser/status'));
}

export async function getLaserZStallEnabled(): Promise<boolean> {
	return (await apiFetch<{ enabled: boolean }>('/calibration/laser/z-stall')).enabled;
}

export async function saveLaserZStallEnabled(enabled: boolean): Promise<boolean> {
	const response = await apiFetch<{ enabled: boolean }>('/calibration/laser/z-stall', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ enabled })
	});

	return response.enabled;
}

export async function abortLaserAutoCalibration(): Promise<LaserAutoCalibrationSnapshot> {
	return normalizeLaserAutoCalibrationSnapshot(
		await apiFetch<Record<string, unknown>>('/calibration/laser/abort', {
			method: 'POST'
		})
	);
}

export interface ScaleStatus {
	stable: boolean;
	zero: boolean;
	overload: boolean;
	valid: boolean;
	raw: number;
	error: string | null;
	error_code: string | null;
}

export interface ScaleCalibrationStatus {
	calibrating: boolean;
	failed: boolean;
	zero_ok: boolean;
	weight_ok: boolean;
	raw: number;
}

export interface ScaleCalibrationParams {
	full_scale: number;
	calibration_weight: number;
	precision: number;
	division: number;
}

export interface ScaleCalibrationResult {
	success: boolean;
	error?: string;
	code?: string;
	status?: ScaleCalibrationStatus;
}

export async function getScaleCalibrationStatus(): Promise<ScaleCalibrationStatus> {
	return apiFetch<ScaleCalibrationStatus>('/robot/debug/scale/calibration/status');
}

export async function getScaleCalibrationParams(): Promise<ScaleCalibrationParams> {
	return apiFetch<ScaleCalibrationParams>('/robot/debug/scale/calibration/params');
}

export async function setScaleCalibrationParams(
	fullScale: number,
	calibrationWeight: number,
	precision: number,
	division: number
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/robot/debug/scale/calibration/params', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			full_scale: fullScale,
			calibration_weight: calibrationWeight,
			precision,
			division
		})
	});
}

export async function calibrateScaleZero(): Promise<ScaleCalibrationResult> {
	return apiFetch<ScaleCalibrationResult>('/robot/debug/scale/calibration/zero', {
		method: 'POST'
	});
}

export async function calibrateScaleWeight(): Promise<ScaleCalibrationResult> {
	return apiFetch<ScaleCalibrationResult>('/robot/debug/scale/calibration/weight', {
		method: 'POST'
	});
}

export async function tareScale(): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/robot/debug/scale/calibration/tare', {
		method: 'POST'
	});
}

export interface SizerCameraConfig {
	device: string | number;
	width: number;
	height: number;
	fps: number;
	flip_horizontal: boolean;
	buffer_size: number;
}

export interface SizerToFConfig {
	ftdi_url: string;
	mux_address: number;
	sensor_address: number;
	channels: number[];
	timing_budget_ms: number;
	read_timeout_s: number;
	samples: number;
	sample_interval_ms: number;
	aggregation: 'median' | 'mean' | 'nearest' | 'farthest';
	distance_mode: 1 | 2 | null;
	roi_width: number | null;
	roi_height: number | null;
	roi_center: number | null;
	preferred_sensor_index: number | null;
}

export interface SizerDetectionConfig {
	mode: 'brightness' | 'rectangle' | 'difference' | 'circle';
	roi_x: number;
	roi_y: number;
	roi_width: number;
	roi_height: number;
	diff_threshold: number;
	hsv_v_min: number;
	hsv_s_max: number;
	white_rgb_min: [number, number, number];
	min_area_px: number;
	blank_frame_path: string;
	contour_selection: 'largest' | 'center';
}

export interface SizerCalibrationParams {
	tof_blank_mm: Array<number | null>;
	mm_per_px_x: number | null;
	mm_per_px_y: number | null;
	apply_depth_compensation: boolean;
}

export interface SizerHistoryConfig {
	save_debug_images: boolean;
	debug_image_dir: string;
	max_recent_results: number;
}

export interface SizerConfig {
	enabled: boolean;
	observer_mode_enabled: boolean;
	measure_on_store: boolean;
	store_measurement_timeout_s: number;
	camera: SizerCameraConfig;
	tof: SizerToFConfig;
	detection: SizerDetectionConfig;
	calibration: SizerCalibrationParams;
	history: SizerHistoryConfig;
}

export interface SizerToFReading {
	sensor_index: number;
	sensor_channel: number;
	depth_mm: number | null;
	depth_delta_mm: number | null;
	error: string | null;
	error_code: string | null;
}

export interface SizerDimensions {
	width: number;
	height: number;
	length: number | null;
}

export interface SizerMeasurement {
	detected: boolean;
	mode: 'brightness' | 'rectangle' | 'difference' | 'circle';
	width_px: number | null;
	height_px: number | null;
	center_x: number | null;
	center_y: number | null;
	frame_width: number;
	frame_height: number;
	depth_mm: number | null;
	depth_delta_mm: number | null;
	sensor_index: number | null;
	sensor_channel: number | null;
	tof_readings: SizerToFReading[];
	dimensions_mm: SizerDimensions | null;
	calibration_warnings: string[];
	timestamp: string;
	duration_ms: number;
	debug_image_path: string | null;
}

export interface SizerStatus {
	enabled?: boolean;
	available?: boolean;
	running?: boolean;
	observer_mode_enabled?: boolean;
	error?: string | null;
	[key: string]: unknown;
}

export async function getSizerStatus(): Promise<SizerStatus> {
	return apiFetch<SizerStatus>('/iobox/sizer/status');
}

export async function getSizerConfig(): Promise<SizerConfig> {
	return apiFetch<SizerConfig>('/iobox/sizer/config');
}

export async function setSizerConfig(config: SizerConfig): Promise<{ success: boolean; config: SizerConfig; status: SizerStatus }> {
	return apiFetch<{ success: boolean; config: SizerConfig; status: SizerStatus }>('/iobox/sizer/config', {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(config)
	});
}

export async function measureSizer(): Promise<{
	success: boolean;
	measurement: SizerMeasurement;
}> {
	return apiFetch<{ success: boolean; measurement: SizerMeasurement }>('/iobox/sizer/measure', {
		method: 'POST'
	});
}

export async function calibrateSizerTofBlank(samples = 20): Promise<{ success: boolean; tof_blank_mm: Array<number | null> }> {
	return apiFetch<{ success: boolean; tof_blank_mm: Array<number | null> }>('/iobox/sizer/calibration/tof-blank', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ samples })
	});
}

export async function captureSizerCameraBlank(): Promise<{
	success: boolean;
	blank_frame_path: string;
}> {
	return apiFetch<{ success: boolean; blank_frame_path: string }>('/iobox/sizer/calibration/camera-blank', {
		method: 'POST'
	});
}


export const getIOBoxSizerStatus = getSizerStatus;
export const getIOBoxSizerConfig = getSizerConfig;
export const setIOBoxSizerConfig = setSizerConfig;
export const measureIOBoxSizer = measureSizer;

export interface ScannerStatus {
	connected: boolean;
	enabled: boolean;
}

export async function getScannerStatus(): Promise<ScannerStatus> {
	return apiFetch<ScannerStatus>('/robot/debug/scanner/status');
}

export async function sendScannerScan(barcode: string): Promise<{ message: string }> {
	return apiFetch<{ message: string }>('/robot/debug/scanner/scan', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ barcode })
	});
}

export type LabelSymbology = 'code128' | 'qr';

export interface PrinterConfig {
	feed_dots: number;
	item_symbology: LabelSymbology;
	qr_module_dots: number;
	human_readable: boolean;
}

export interface PrinterStatus {
	enabled: boolean;
	connected: boolean;
	healthy: boolean;
	simulated: boolean;
	error: string | null;
	error_code: string | null;
	paper_out: boolean;
	paper_near_end: boolean;
	cover_open: boolean;
	cutter_error: boolean;
	recoverable_error: boolean;
	unrecoverable_error: boolean;
	auto_recoverable_error: boolean;
}

export interface PrintLabelResult {
	message: string;
	barcode: string;
	printed: boolean;
	symbology: LabelSymbology;
}

export async function getPrinterConfig(): Promise<PrinterConfig> {
	return apiFetch<PrinterConfig>('/print/config');
}

export async function setPrinterConfig(config: Partial<PrinterConfig>): Promise<PrinterConfig> {
	return apiFetch<PrinterConfig>('/print/config', {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(config)
	});
}

export async function getPrinterStatus(): Promise<PrinterStatus> {
	return apiFetch<PrinterStatus>('/print/status');
}

export async function printPrinterLabel(
	barcode: string,
	symbology: LabelSymbology | null = null
): Promise<PrintLabelResult> {
	return apiFetch<PrintLabelResult>('/print', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(symbology === null ? { barcode } : { barcode, symbology })
	});
}

export interface MotorInfo {
	name: string;
	motor_id: number;
}

export interface MotorList {
	io: MotorInfo[];
	tool: MotorInfo[];
}

export async function getMotors(): Promise<MotorList> {
	return apiFetch<MotorList>('/robot/debug/motors');
}

export async function simulateMotorCrash(motorName: string): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/robot/debug/motors/${motorName}/crash`, {
		method: 'POST'
	});
}

export async function clearMotorAlarm(motorName: string): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/robot/debug/motors/${motorName}/clear`, {
		method: 'POST'
	});
}

// allowExtendedTool lets Y move or home with the stage or Z out; pass it only after the developer
// confirmed. Without it a 409 y_axis_tool_not_retracted (ApiError.detail.code) refuses the motion.
export async function homeMotor(
	motorName: string,
	options?: ExtendedToolOption
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(motorHomePath(motorName, options), {
		method: 'POST'
	});
}

export function isRobotCrashedError(err: unknown): boolean {
	return err instanceof ApiError && err.status === 409 && err.detail?.code === 'robot_crashed';
}

export function isToolNotRetractedError(err: unknown): boolean {
	return err instanceof ApiError && err.status === 409 && err.detail?.code === 'y_axis_tool_not_retracted';
}

export interface MotorProbeResult {
	motor_name: string;
	responsive: boolean;
	position_mm: number | null;
	error: string | null;
}

export interface MotorProbeResponse {
	results: MotorProbeResult[];
	busy: boolean;
	reason: string | null;
}

export async function probeMotors(): Promise<MotorProbeResponse> {
	return apiFetch<MotorProbeResponse>('/robot/debug/motors/probe', {
		method: 'POST'
	});
}

export interface MotorLimitSwitchState {
	motor_name: string;
	enabled: boolean;
	min_engaged: boolean | null;
	error: string | null;
}

export async function getMotorLimitSwitches(): Promise<{
	results: MotorLimitSwitchState[];
}> {
	return apiFetch<{ results: MotorLimitSwitchState[] }>('/robot/debug/motors/limit_switches');
}

export async function getMotorLimitSwitch(motorName: string): Promise<MotorLimitSwitchState> {
	return apiFetch<MotorLimitSwitchState>(`/robot/debug/motors/${motorName}/limit_switches`);
}

export async function moveMotor(
	motorName: string,
	positionMm: number,
	options?: ExtendedToolOption
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/robot/debug/motors/${motorName}/move`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(motorMoveBody(positionMm, options))
	});
}

export type CherryPickerMotorName = 'cp_x' | 'cp_y' | 'cp_z' | 'cp_tube_gripper' | 'cp_revolute';

export type CherryPickerMotorUnit = 'mm' | 'percent' | 'degrees';

export interface CherryPickerMotor {
	name: CherryPickerMotorName;
	unit: CherryPickerMotorUnit;
	connected: boolean;
	// null when the drive did not answer or the gripper is not homed
	position: number | null;
	// null for the revolute, which has no home
	homed: boolean | null;
	minimum: number;
	maximum: number;
}

export interface CherryPickerMotors {
	enabled: boolean;
	// a cherry picker motion is running, so the motors were not read
	busy: boolean;
	motors: CherryPickerMotor[];
}

export async function getCherryPickerMotors(): Promise<CherryPickerMotors> {
	return apiFetch<CherryPickerMotors>('/cherry-picker/motors');
}

// zGuard false lets X and Y move with Z lowered, for this move only
export async function moveCherryPickerMotor(
	motorName: CherryPickerMotorName,
	position: number,
	zGuard = true
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/cherry-picker/motors/${motorName}/move`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ position, z_guard: zGuard })
	});
}

// zGuard false lets X and Y move with Z lowered, for this jog only
export async function jogCherryPickerMotor(
	motorName: CherryPickerMotorName,
	delta: number,
	zGuard = true
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/cherry-picker/motors/${motorName}/jog`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ delta, z_guard: zGuard })
	});
}

export interface CherryPickerHoming {
	enabled: boolean;
	// motors with a home that are not homed, in the order to home them one by one
	unhomed: CherryPickerMotorName[];
}

export async function getCherryPickerHoming(): Promise<CherryPickerHoming> {
	return apiFetch<CherryPickerHoming>('/cherry-picker/homing');
}

// zGuard false lets X, Y or the tube gripper home with Z lowered, for this home only
export async function homeCherryPickerMotor(
	motorName: CherryPickerMotorName,
	zGuard = true
): Promise<{ success: boolean }> {
	const query = zGuard ? '' : '?z_guard=false';
	return apiFetch<{ success: boolean }>(`/cherry-picker/motors/${motorName}/home${query}`, { method: 'POST' });
}

export async function homeCherryPicker(): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/cherry-picker/home', {
		method: 'POST'
	});
}

export type CherryPickerCommand = 'safe-move' | 'pick' | 'place';

// Safe move: Z up, X and Y, then Z down. Pick grips at the end, place opens; both then raise Z.
export async function runCherryPickerCommand(
	command: CherryPickerCommand,
	// an axis left null stays where it is
	position: { x_mm: number | null; y_mm: number | null; z_mm: number | null }
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/cherry-picker/${command}`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(position)
	});
}

export type CherryPickerTubeCommand = 'pick-tube' | 'place-tube';

// Pick the tube in, or place the held tube in, a well of the labware on a shelf slot. A null
// well is the next one in reading order: the first holding a tube for a pick, the first empty
// one for a place. Returns the well used.
export async function runCherryPickerTubeCommand(
	command: CherryPickerTubeCommand,
	target: { slot_id: number; well: string | null }
): Promise<{ success: boolean; well: string }> {
	return apiFetch<{ success: boolean; well: string }>(`/cherry-picker/${command}`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(target)
	});
}

// Pick a tube from one well and place it in another, as one motion.
export async function cherryPickTube(move: {
	from_slot_id: number;
	from_well: string;
	to_slot_id: number;
	to_well: string;
}): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/cherry-picker/cherry-pick', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(move)
	});
}

type CherryPickerPoint = [number, number, number];

// The laser calibration being set up: gantry X, Y, Z (mm) with the tube gripper, then with the
// laser, over one mark; and where the laser sits now in the gantry's frame.
export interface CherryPickerLaserCalibration {
	enabled: boolean;
	gantry: CherryPickerPoint | null;
	laser: CherryPickerPoint | null;
	laser_reading_mm: number | null;
	laser_position: CherryPickerPoint | null;
}

export async function getCherryPickerLaserCalibration(): Promise<CherryPickerLaserCalibration> {
	return apiFetch<CherryPickerLaserCalibration>('/cherry-picker/laser-calibration');
}

export type CherryPickerLaserCalibrationStep = 'gantry' | 'laser-manual' | 'save';

// Record the gantry side, record the laser side (the server reads the laser), or calculate
// and save.
export async function runCherryPickerLaserCalibrationStep(
	step: CherryPickerLaserCalibrationStep
): Promise<CherryPickerLaserCalibration> {
	return apiFetch<CherryPickerLaserCalibration>(`/cherry-picker/laser-calibration/${step}`, {
		method: 'POST'
	});
}

// One laser sweep: fly X or Y from start to end (mm) with the other axis held at fixed_mm.
// The server raises Z first and homes the gantry after.
export interface CherryPickerLaserSweepRequest {
	axis: 'cp_x' | 'cp_y';
	start_mm: number;
	end_mm: number;
	fixed_mm: number;
	feed_mm_s: number;
}

export interface CherryPickerLaserSweepSample {
	// encoder position read just after the laser reading
	position_mm: number;
	// where the beam was for the reading: the encoder position corrected for the read lag
	beam_position_mm: number;
	// null when the laser saw nothing in range
	depth_mm: number | null;
	elapsed_s: number;
}

export interface CherryPickerLaserSweep {
	axis: CherryPickerMotorName;
	start_mm: number;
	end_mm: number;
	fixed_mm: number;
	feed_mm_s: number;
	rpm: number;
	capture_latency_s: number;
	dropped_slow_reads: number;
	// readings skipped because a reply on the bus was garbled or missing
	failed_reads: number;
	duration_s: number;
	samples: CherryPickerLaserSweepSample[];
}

// Waits for the whole sweep and the home after it: up to a couple of minutes.
export async function recordCherryPickerLaserSweep(
	request: CherryPickerLaserSweepRequest
): Promise<CherryPickerLaserSweep> {
	return apiFetch<CherryPickerLaserSweep>('/cherry-picker/laser-sweep', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(request)
	});
}

// Shelf calibration: Y sweep lines find the shelf's front edge, X sweep lines find the slot
// dividers, and Save places the shelf and its slots where they say. Every line runs high to low.
export interface CherryPickerShelfEdgeLine {
	line: number;
	x_mm: number;
	// gantry Y where the laser first met the shelf; null when it did not
	edge_y_mm: number | null;
	surface_mm: number | null;
	samples: CherryPickerLaserSweepSample[];
}

export interface CherryPickerSlotDivider {
	// gantry X of the face the sweep left the divider by, where the reading increases: where the next slot starts
	falling_mm: number | null;
	// gantry X of the face the sweep met the divider by, where the reading drops
	rising_mm: number | null;
	width_mm: number | null;
	// both faces stood next to shelf floor, so the width can be judged
	width_checked: boolean;
}

export interface CherryPickerDividerLine {
	line: number;
	y_mm: number;
	floor_mm: number | null;
	dividers: CherryPickerSlotDivider[];
	samples: CherryPickerLaserSweepSample[];
}

export interface CherryPickerShelfFit {
	x_mm: number;
	y_mm: number;
	// the front edge's turn off the gantry's -X; positive turns the shelf's +Y towards the gantry's -Y
	rotation_deg: number;
	// that turn as a 2D rotation matrix in gantry X, Y
	rotation: number[][];
	num_slots: number;
	pitch_mm: number;
	expected_pitch_mm: number;
	residuals_mm: number[];
	// the shelf floor's laser reading: Save makes it the shelf's Z
	floor_mm: number;
	// farthest an edge line's point lies from the fitted front edge
	edge_residual_mm: number;
	line_spread_mm: number;
	agreement_tolerance_mm: number;
	// the first divider's turn off square to the front edge
	divider_skew_deg: number | null;
	widths_ok: boolean;
}

export interface CherryPickerSavedShelf {
	x_mm: number;
	y_mm: number;
	z_mm: number;
	rotation_deg: number;
	num_slots: number;
	pitch_mm: number;
	slots: { id: number; y_mm: number; occupied: boolean }[];
}

export interface CherryPickerShelfCalibration {
	enabled: boolean;
	edge_lines: CherryPickerShelfEdgeLine[];
	divider_lines: CherryPickerDividerLine[];
	// null until the lines are enough to save
	fit: CherryPickerShelfFit | null;
	shelf: CherryPickerSavedShelf | null;
}

export async function getCherryPickerShelfCalibration(): Promise<CherryPickerShelfCalibration> {
	return apiFetch<CherryPickerShelfCalibration>('/cherry-picker/shelf-calibration');
}

interface CherryPickerShelfSweepLine {
	line: number;
	// high end; the sweep runs down to end_mm
	start_mm: number;
	end_mm: number;
	feed_mm_s: number;
}

// One Y sweep at gantry X x_mm. Waits for the sweep and the home after it.
export async function findCherryPickerShelfEdge(
	request: CherryPickerShelfSweepLine & { x_mm: number }
): Promise<CherryPickerShelfCalibration> {
	return apiFetch<CherryPickerShelfCalibration>('/cherry-picker/shelf-calibration/edge', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(request)
	});
}

// One X sweep at gantry Y y_mm. Waits for the sweep and the home after it.
export async function findCherryPickerSlotDividers(
	request: CherryPickerShelfSweepLine & { y_mm: number }
): Promise<CherryPickerShelfCalibration> {
	return apiFetch<CherryPickerShelfCalibration>('/cherry-picker/shelf-calibration/dividers', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(request)
	});
}

export async function saveCherryPickerShelfCalibration(): Promise<CherryPickerShelfCalibration> {
	return apiFetch<CherryPickerShelfCalibration>('/cherry-picker/shelf-calibration/save', { method: 'POST' });
}

// The shelf's slots: each origin in shelf frame and in the gantry's frame, and its labware.
export interface CherryPickerSlotLabware {
	// the definition it was placed from; null when that file has changed since
	key: string | null;
	rows: number;
	columns: number;
	pitch_mm: number;
	tube: string;
	// one cell per well, rows A, B, ... each holding columns 1, 2, ...: 1 occupied, 0 empty
	occupancy_grid: number[][];
}

export interface CherryPickerSlot {
	id: number;
	shelf_x_mm: number;
	shelf_y_mm: number;
	// where Move takes X and Y (Z stays up)
	gantry_x_mm: number;
	gantry_y_mm: number;
	gantry_z_mm: number;
	labware: CherryPickerSlotLabware | null;
}

export interface CherryPickerSlots {
	enabled: boolean;
	// labware definition names, for Add Labware
	labware: string[];
	slots: CherryPickerSlot[];
}

export async function getCherryPickerSlots(): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>('/cherry-picker/slots');
}

// Raise Z, then move X and Y over the slot's origin.
export async function moveCherryPickerToSlot(slotId: number): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>(`/cherry-picker/slots/${slotId}/move`, {
		method: 'POST'
	});
}

// Raises Z, then moves X and Y over `well` (such as "A1") of the labware in the slot; Z stays up.
export async function moveCherryPickerToWell(slotId: number, well: string): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>(`/cherry-picker/slots/${slotId}/wells/${encodeURIComponent(well)}/move`, {
		method: 'POST'
	});
}

// Places `labware` in the slot; `replace` takes out the labware already there in the same save.
export async function addCherryPickerSlotLabware(
	slotId: number,
	labware: string,
	replace = false
): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>(`/cherry-picker/slots/${slotId}/labware`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ labware, replace })
	});
}

export async function removeCherryPickerSlotLabware(slotId: number): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>(`/cherry-picker/slots/${slotId}/labware`, {
		method: 'DELETE'
	});
}

// Mark a well of a slot's labware occupied or empty; the shelf is saved with it.
export async function setCherryPickerWellOccupancy(
	slotId: number,
	well: string,
	occupied: boolean
): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>(
		`/cherry-picker/slots/${slotId}/wells/${encodeURIComponent(well)}/occupancy`,
		{ method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ occupied }) }
	);
}

// Mark every well of a slot's labware occupied (full) or empty, in one save of the shelf.
export async function setCherryPickerLabwareOccupancy(slotId: number, occupied: boolean): Promise<CherryPickerSlots> {
	return apiFetch<CherryPickerSlots>(`/cherry-picker/slots/${slotId}/occupancy`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ occupied })
	});
}

// The front-module shelf assigned to the cherry picker, its cells, and the cell under each slot.
export interface CherryPickerShelfAssignment {
	enabled: boolean;
	side: string;
	// null until a shelf is assigned
	shelf_idx: number | null;
	// the top front shelf (largest index): the default, assigned at startup when none is and it is free
	top_shelf_idx: number | null;
	cells: number[];
	// the cherry picker's calibrated slots; null without a running cherry picker
	slot_count: number | null;
	// cell under each slot, by slot id; null unless there is one cell per slot
	slot_cells: Record<string, number> | null;
}

export async function getCherryPickerShelfAssignment(): Promise<CherryPickerShelfAssignment> {
	return apiFetch<CherryPickerShelfAssignment>('/cherry-picker/shelf-assignment');
}

// Give the cherry picker a front-module shelf; its cells then take docked trays only. Slot 1
// sits over the shelf's first cell.
export async function assignCherryPickerShelf(shelfIdx: number): Promise<CherryPickerShelfAssignment> {
	return apiFetch<CherryPickerShelfAssignment>('/cherry-picker/shelf-assignment', {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ shelf_idx: shelfIdx })
	});
}

export async function clearCherryPickerShelf(): Promise<CherryPickerShelfAssignment> {
	return apiFetch<CherryPickerShelfAssignment>('/cherry-picker/shelf-assignment', { method: 'DELETE' });
}

// A labware rack with its own barcode. Its tray is stored like an item with the rack's barcode,
// but only in a Labware cell; dock and undock move it to the cherry picker's shelf and back.
export interface CherryPickerRack {
	barcode: string;
	labware: string;
	// rows A, B, ... each holding columns 1, 2, ...: 1 occupied, 0 empty
	occupancy_grid: number[][];
	// the Labware cell its tray is stored in; null when not stored
	home: CellLocation | null;
	// docking, docked, undocking or transfer_failed while away for the cherry picker; null when not
	dock_status: string | null;
	// the cherry picker slot its tray is docked under, or moving to or from
	docked_slot_id: number | null;
}

export interface CherryPickerRacks {
	racks: CherryPickerRack[];
}

export async function getCherryPickerRacks(): Promise<CherryPickerRacks> {
	return apiFetch<CherryPickerRacks>('/cherry-picker/racks');
}

// Register a rack with every well holding a tube (filled) or every well empty.
export async function registerCherryPickerRack(
	barcode: string,
	labware: string,
	filled: boolean
): Promise<CherryPickerRacks> {
	return apiFetch<CherryPickerRacks>('/cherry-picker/racks', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ barcode, labware, filled })
	});
}

export async function deleteCherryPickerRack(barcode: string): Promise<CherryPickerRacks> {
	return apiFetch<CherryPickerRacks>(`/cherry-picker/racks/${encodeURIComponent(barcode)}`, { method: 'DELETE' });
}

// Queue the robot to store the rack's tray from the IO box: the server sends it to the first
// free Labware cell.
export async function storeCherryPickerRack(barcode: string): Promise<RobotCommandReceipt> {
	return apiFetch<RobotCommandReceipt>('/robot/commands', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ command: 'store_item', item: { barcode } })
	});
}

// Queue the robot to bring the rack's tray from its Labware cell to the IO box.
export async function retrieveCherryPickerRack(home: CellLocation): Promise<RobotCommandReceipt> {
	return apiFetch<RobotCommandReceipt>('/robot/commands', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			command: 'retrieve_item',
			location: { side: home.side, shelf_idx: home.shelf_idx, cell_idx: home.cell_idx }
		})
	});
}

// A queued robot command's lifecycle; result is null until it ends, and a failed one carries the
// operator sentence in result.error.
export interface RobotCommandState {
	command_id: string;
	status: 'queued' | 'running' | 'succeeded' | 'failed';
	result: { message?: string; error?: string; code?: string } | null;
}

export async function getRobotCommand(commandId: string): Promise<RobotCommandState> {
	return apiFetch<RobotCommandState>(`/robot/commands/${encodeURIComponent(commandId)}`);
}

// Queue the robot to carry the rack's tray from its Labware cell to the cell under the slot.
export async function dockCherryPickerRack(barcode: string, slotId: number): Promise<CherryPickerRacks> {
	return apiFetch<CherryPickerRacks>(`/cherry-picker/racks/${encodeURIComponent(barcode)}/dock`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ slot_id: slotId })
	});
}

// Queue the robot to carry the rack's docked tray back to its Labware cell.
export async function undockCherryPickerRack(barcode: string): Promise<CherryPickerRacks> {
	return apiFetch<CherryPickerRacks>(`/cherry-picker/racks/${encodeURIComponent(barcode)}/undock`, {
		method: 'POST'
	});
}

// Record that a person put the rack's tray back in its Labware cell after a dock or undock
// that failed or never finished.
export async function putCherryPickerRackHome(barcode: string): Promise<CherryPickerRacks> {
	return apiFetch<CherryPickerRacks>(`/cherry-picker/racks/${encodeURIComponent(barcode)}/put-home`, {
		method: 'POST'
	});
}

// The cherry picker laser's distance now, or why there is none.
export interface CherryPickerLaser {
	enabled: boolean;
	// the config turns the laser on
	fitted: boolean;
	// a cherry picker motion runs, so the laser was not read
	busy: boolean;
	connected: boolean;
	distance_mm: number | null;
	// a real return, within the laser's range
	in_range: boolean;
}

export async function getCherryPickerLaser(): Promise<CherryPickerLaser> {
	return apiFetch<CherryPickerLaser>('/cherry-picker/laser');
}

// Place the laser at an X, Y, Z offset in the gantry's frame, entered by hand in place of a
// measured calibration, and save it.
export async function setCherryPickerLaserOffset(offset: {
	x_mm: number;
	y_mm: number;
	z_mm: number;
}): Promise<CherryPickerLaserCalibration> {
	return apiFetch<CherryPickerLaserCalibration>('/cherry-picker/laser-calibration/offset', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(offset)
	});
}

export interface WifiNetwork {
	ssid: string;
	signal: number;
	security: string;
	in_use: boolean;
}

export interface WifiNetworkList {
	networks: WifiNetwork[];
}

export interface WifiConnectResponse {
	success: boolean;
	ssid: string;
	message: string;
}

export async function scanWifiNetworks(): Promise<WifiNetworkList> {
	return apiFetch<WifiNetworkList>('/wifi/networks');
}

export interface WifiStatus {
	connected: boolean;
	ssid: string | null;
	radio_enabled: boolean;
	configured: boolean;
	standby: boolean;
}

export async function getWifiStatus(): Promise<WifiStatus> {
	return apiFetch<WifiStatus>('/wifi/status');
}

export async function setWifiRadio(enabled: boolean): Promise<WifiStatus> {
	return apiFetch<WifiStatus>('/wifi/radio', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ enabled })
	});
}

export async function connectWifi(ssid: string, password: string): Promise<WifiConnectResponse> {
	return apiFetch<WifiConnectResponse>('/wifi/connect', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ ssid, password })
	});
}

export type GripperState = 'grip' | 'release';

export async function controlGripper(state: GripperState): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/robot/gripper?state=${state}`, {
		method: 'POST'
	});
}

export type DoorAction = 'open' | 'close' | 'home';

export async function controlDoor(
	action: DoorAction,
	options?: { allowCrashed?: boolean }
): Promise<{ success: boolean }> {
	const confirmed = options?.allowCrashed === true ? '&allow_crashed=true' : '';

	return apiFetch<{ success: boolean }>(`/robot/debug/door?action=${action}${confirmed}`, {
		method: 'POST'
	});
}

export type CabinetLatchAction = 'passive' | 'release';

export interface CabinetDoorState {
	top_closed: boolean;
	bottom_closed: boolean;
	closed: boolean;
	top_open: boolean;
	bottom_open: boolean;
	open: boolean;
}

export interface CabinetLatchState {
	top_released: boolean;
	bottom_released: boolean;
	released: boolean;
	top_engaged: boolean;
	bottom_engaged: boolean;
	engaged: boolean;
}

export interface CabinetReleaseResponse {
	success: boolean;
	action: CabinetLatchAction;
	doors: CabinetDoorState;
	latches: CabinetLatchState;
}

export interface CabinetStatusResponse {
	configured: boolean;
	doors: CabinetDoorState | null;
	latches: CabinetLatchState | null;
}

export async function getCabinetStatus(): Promise<CabinetStatusResponse> {
	return apiFetch<CabinetStatusResponse>('/cabinet/status');
}

export async function controlCabinetRelease(
	action: CabinetLatchAction
): Promise<CabinetReleaseResponse> {
	return apiFetch<CabinetReleaseResponse>(`/cabinet/release?action=${action}`, {
		method: 'POST'
	});
}

export async function acknowledgeSafety(): Promise<{ message: string }> {
	return apiFetch<{ message: string }>('/robot/safety/acknowledge', {
		method: 'POST'
	});
}

export interface SafetyGuardOverrideResponse {
	active: boolean;
	motion_blocked: boolean;
	awaiting_ack: boolean;
	can_acknowledge: boolean;
	active_sources: string[];
	sources: Record<string, Record<string, unknown>>;
	interruption_id: number;
	last_changed_at: string | null;
	bypassed: boolean;
	component_bypasses?: Record<string, boolean>;
}

export type SafetyComponent = 'light_curtain' | 'cabinet_doors';

export async function setBypassSafetyGuard(bypass: boolean): Promise<SafetyGuardOverrideResponse> {
	return apiFetch<SafetyGuardOverrideResponse>('/robot/safety/override', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ bypass })
	});
}

export async function setBypassSafetyComponent(
	component: SafetyComponent,
	bypass: boolean
): Promise<SafetyGuardOverrideResponse> {
	return apiFetch<SafetyGuardOverrideResponse>('/robot/safety/override/component', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ component, bypass })
	});
}

export interface IOBoxPosition {
	pickup_low_x: number;
	pickup_low_y: number;
	pickup_high_x: number;
	pickup_high_y: number;
	z_extension: number;
	stage_extension: number;
	multi_item_x: number;
	multi_item_y: number;
	multi_item_z_extension: number;
	multi_item_stage_extension: number;
	warnings?: string[];
}

export type IOBoxPositionName = 'low' | 'high' | 'multi_item';

export async function getIOBoxCalibration(): Promise<IOBoxPosition> {
	return apiFetch<IOBoxPosition>('/calibration/iobox');
}

export async function moveToIOBoxPosition(position: IOBoxPositionName): Promise<IOBoxPosition> {
	return apiFetch<IOBoxPosition>(`/calibration/iobox/move?position=${position}`, {
		method: 'POST'
	});
}

export async function jogIOBoxAxis(
	position: IOBoxPositionName,
	axis: 'x' | 'y' | 'z' | 'stage',
	delta: number
): Promise<IOBoxPosition> {
	return apiFetch<IOBoxPosition>('/calibration/iobox/jog', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ position, axis, delta })
	});
}

export async function testIOBoxSequence(
	withGripper: boolean = false
): Promise<{ success: boolean }> {
	const params = new URLSearchParams();

	if (withGripper === true) {
		params.set('with_gripper', 'true');
	}

	const query = params.toString();
	const url = `/calibration/iobox/test${query !== '' ? `?${query}` : ''}`;

	return apiFetch<{ success: boolean }>(url, {
		method: 'POST'
	});
}

export async function testIOBoxMultiItemCycle(): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/calibration/iobox/test/multi-item', {
		method: 'POST'
	});
}

export async function saveIOBoxCalibration(params: IOBoxPosition): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/calibration/iobox/save', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(params)
	});
}

export interface IOBoxDoorPosition {
	close: number;
	open: number;
}

export async function getIOBoxDoorPosition(): Promise<IOBoxDoorPosition> {
	return apiFetch<IOBoxDoorPosition>('/calibration/iobox/door');
}

export async function moveIOBoxDoor(
	position: 'close' | 'open',
	close: number,
	open: number
): Promise<{
	success: boolean;
	position: 'close' | 'open';
	position_mm: number;
}> {
	return apiFetch<{
		success: boolean;
		position: 'close' | 'open';
		position_mm: number;
	}>('/calibration/iobox/door/move', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ position, close, open })
	});
}

export async function saveIOBoxDoorPosition(
	close: number,
	open: number
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/calibration/iobox/door/save', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ close, open })
	});
}

export interface RotationAngles {
	front: number;
	back: number;
}

export async function getRotationAngles(): Promise<RotationAngles> {
	return apiFetch<RotationAngles>('/calibration/rotation');
}

export async function rotateToAngle(angle: number): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>(`/calibration/rotation/rotate?angle=${angle}`, {
		method: 'POST'
	});
}

export async function saveRotationAngles(
	front: number,
	back: number
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/calibration/rotation/save', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ front, back })
	});
}

export interface FridgeDoorCalibration {
	left: number;
	center: number;
	right: number;
	lower_limit: number;
	upper_limit: number;
}

export async function getFridgeDoorCalibration(): Promise<FridgeDoorCalibration> {
	return apiFetch<FridgeDoorCalibration>('/calibration/fridge');
}

export async function moveFridgeDoor(
	position: number
): Promise<{ success: boolean; position: number }> {
	return apiFetch<{ success: boolean; position: number }>('/calibration/fridge/move', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ position })
	});
}

export async function saveFridgeDoorCalibration(
	left: number,
	center: number,
	right: number
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/calibration/fridge/save', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ left, center, right })
	});
}

export interface ShelfStageExtension {
	front: number;
	back: number;
}

export async function getShelfStageExtension(): Promise<ShelfStageExtension> {
	return apiFetch<ShelfStageExtension>('/calibration/shelf');
}

export async function saveShelfStageExtension(
	front: number,
	back: number
): Promise<{ success: boolean }> {
	return apiFetch<{ success: boolean }>('/calibration/shelf/save', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ front, back })
	});
}

export async function moveStage(
	position: number
): Promise<{ position: number; warnings?: string[] }> {
	return apiFetch<{ position: number; warnings?: string[] }>('/calibration/stage/move', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ position })
	});
}
