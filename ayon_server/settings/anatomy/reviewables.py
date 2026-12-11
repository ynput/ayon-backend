from ayon_server.settings.common import BaseSettingsModel
from ayon_server.settings.settings_field import SettingsField


class Reviewables(BaseSettingsModel):
    thumbnail_duration_split: float = SettingsField(
        0.0,
        ge=0.0,
        le=1.0,
        title="Thumbnail frame position",
        description=(
            "Frame of a video uploaded in the web interface used as its "
            "thumbnail, as a fraction of the video duration "
            "(0 is the first frame, 0.5 the middle frame)."
        ),
    )
