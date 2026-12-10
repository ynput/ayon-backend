from urllib.parse import urlsplit

# Self-contained media only. Never allow playlist/indirection demuxers such as
# hls, dash, concat or image2: they can open paths supplied by the upload.
# The *_pipe image demuxers read the input itself, without filename patterns.
MEDIA_FORMATS = (
    "mov,matroska,webm,avi,mpeg,mpegts,mxf,ogg,flv,asf,dv,"
    "mp3,wav,flac,aac,aiff,"
    "png_pipe,jpeg_pipe,gif,gif_pipe,apng,tiff_pipe,bmp_pipe,webp_pipe,"
    "ico,psd_pipe,exr_pipe,dpx_pipe"
)


def media_input_args(path: str) -> list[str]:
    """Input-only restrictions for ffmpeg and ffprobe, before opening uploads.

    Remote storage may use HTTP (e.g. local S3) or HTTPS. Protocol restrictions
    alone cannot prevent a remote playlist from requesting another HTTP host;
    the format allowlist must be applied to remote and local inputs alike.
    """
    remote = urlsplit(path).scheme.lower() in {"http", "https"}
    return [
        "-protocol_whitelist",
        "http,https,tcp,tls" if remote else "file",
        "-format_whitelist",
        MEDIA_FORMATS,
    ]
