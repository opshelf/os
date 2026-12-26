"""The cherry picker: gantry, tube gripper and revolute, and their config models."""

# config.models embeds CherryPickerConfig from this package's models, which in turn
# import openshelf_os.config. Loading openshelf_os.config first means it is complete before
# anything here needs it, whichever of the two is imported first.
import openshelf_os.config  # noqa: F401
