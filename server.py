import logging
import os
from urllib.parse import quote

import requests
import yt_dlp
from ask_sdk_core.dispatch_components import AbstractExceptionHandler, AbstractRequestHandler
from ask_sdk_core.skill_builder import SkillBuilder
from ask_sdk_core.utils import is_intent_name, is_request_type
from ask_sdk_model.interfaces.audioplayer import (
    AudioItem,
    PlayBehavior,
    PlayDirective,
    StopDirective,
    Stream,
)
from ask_sdk_model.interfaces.audioplayer.audio_item_metadata import AudioItemMetadata
from flask import Flask, Response, jsonify, request, stream_with_context

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("my-tube")
os.environ["PATH"] = "/opt/render/.deno/bin" + os.pathsep + os.path.expanduser("~/.deno/bin") + os.pathsep + os.environ.get("PATH", "")

app = Flask(__name__)

STATE = {
    "last_token": None,
    "last_url": None,
    "last_title": None,
    "last_offset": 0,
    "stream_cache": {},
}


def get_cookie_file():
    cookies_env = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if not cookies_env:
        return None
    path = "/tmp/yt_cookies.txt"
    with open(path, "w", encoding="utf-8") as f:
        f.write(cookies_env)
    return path


def search_youtube_audio(query: str):
    """Search YouTube and extract the best m4a audio stream metadata."""
    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": False,
        "no_warnings": False,
        "default_search": "ytsearch1",
        "extract_flat": False,
    }
    cookie_file = get_cookie_file()
    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file
    else:
        ydl_opts["extractor_args"] = {"youtube": {"player_client": ["android_vr", "tv_embedded", "ios"]}}

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{query}", download=False)
        entries = info.get("entries") if info else None
        video = entries[0] if entries else info
        if not video:
            return None
        video_id = video.get("id") or "track"
        title = video.get("title") or query
        stream_url = video.get("url")
        if not stream_url and video.get("formats"):
            m4a = [
                f for f in video["formats"]
                if f.get("acodec") != "none" and f.get("ext") == "m4a" and f.get("url")
            ]
            stream_url = (
                m4a[-1]["url"]
                if m4a
                else next(
                    (f["url"] for f in reversed(video["formats"]) if f.get("acodec") != "none" and f.get("url")),
                    None,
                )
            )
        if not stream_url:
            return None
        STATE["stream_cache"][video_id] = {"url": stream_url, "title": title}
        return {"id": video_id, "title": title, "url": stream_url}


def get_public_base_url():
    proto = request.headers.get("X-Forwarded-Proto", "https")
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{proto}://{host}"


class LaunchRequestHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("LaunchRequest")(handler_input)

    def handle(self, handler_input):
        return (
            handler_input.response_builder.speak(
                "Welcome to My Tube. Say play followed by any song or video name."
            )
            .ask("What would you like me to play?")
            .response
        )


class PlayVideoIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("PlayVideoIntent")(handler_input)

    def handle(self, handler_input):
        slots = handler_input.request_envelope.request.intent.slots or {}
        q = slots.get("query").value if slots.get("query") and slots.get("query").value else None
        if not q:
            return (
                handler_input.response_builder.speak("Please tell me what to play.")
                .ask("What song or video should I play?")
                .response
            )
        try:
            res = search_youtube_audio(q)
        except Exception:
            logger.exception("YouTube search failed")
            return handler_input.response_builder.speak(
                f"Sorry, I could not fetch {q} from YouTube right now."
            ).response
        if not res:
            return handler_input.response_builder.speak(
                f"Sorry, I could not find {q} on YouTube."
            ).response
        proxy_url = f"{get_public_base_url()}/stream/{quote(res['id'])}.m4a"
        STATE.update(
            {
                "last_token": res["id"],
                "last_url": proxy_url,
                "last_title": res["title"],
                "last_offset": 0,
            }
        )
        directive = PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ALL,
            audio_item=AudioItem(
                stream=Stream(token=res["id"], url=proxy_url, offset_in_milliseconds=0),
                metadata=AudioItemMetadata(title=res["title"], subtitle="My Tube"),
            ),
        )
        return (
            handler_input.response_builder.speak(f"Playing {res['title']}")
            .add_directive(directive)
            .set_should_end_session(True)
            .response
        )


class PauseOrStopIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return (
            is_intent_name("AMAZON.PauseIntent")(handler_input)
            or is_intent_name("AMAZON.StopIntent")(handler_input)
            or is_intent_name("AMAZON.CancelIntent")(handler_input)
        )

    def handle(self, handler_input):
        return (
            handler_input.response_builder.add_directive(StopDirective())
            .set_should_end_session(True)
            .response
        )


class ResumeIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.ResumeIntent")(handler_input)

    def handle(self, handler_input):
        if not STATE["last_url"]:
            return handler_input.response_builder.speak(
                "Nothing is paused right now. Say play followed by a song name."
            ).response
        directive = PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ALL,
            audio_item=AudioItem(
                stream=Stream(
                    token=STATE["last_token"] or "track",
                    url=STATE["last_url"],
                    offset_in_milliseconds=STATE["last_offset"],
                ),
                metadata=AudioItemMetadata(
                    title=STATE["last_title"] or "My Tube", subtitle="My Tube"
                ),
            ),
        )
        return (
            handler_input.response_builder.add_directive(directive)
            .set_should_end_session(True)
            .response
        )


class HelpIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        s = "Say, Alexa, ask my tube to play, followed by any song or video name."
        return handler_input.response_builder.speak(s).ask(s).response


class FallbackIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input):
        s = "Sorry, I didn't catch that. Say play followed by a song name."
        return handler_input.response_builder.speak(s).ask(s).response


class AudioPlayerEventHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        t = handler_input.request_envelope.request.object_type or ""
        return t.startswith("AudioPlayer.") or t == "System.ExceptionEncountered"

    def handle(self, handler_input):
        req = handler_input.request_envelope.request
        if getattr(req, "offset_in_milliseconds", None) is not None:
            STATE["last_offset"] = req.offset_in_milliseconds
        return handler_input.response_builder.response


class SessionEndedRequestHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("SessionEndedRequest")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.response


class CatchAllExceptionHandler(AbstractExceptionHandler):
    def can_handle(self, handler_input, exception):
        return True

    def handle(self, handler_input, exception):
        logger.exception("Error", exc_info=exception)
        return handler_input.response_builder.speak(
            "Sorry, something went wrong. Please try again."
        ).response


sb = SkillBuilder()
for h in [
    LaunchRequestHandler(),
    PlayVideoIntentHandler(),
    PauseOrStopIntentHandler(),
    ResumeIntentHandler(),
    HelpIntentHandler(),
    FallbackIntentHandler(),
    AudioPlayerEventHandler(),
    SessionEndedRequestHandler(),
]:
    sb.add_request_handler(h)
sb.add_exception_handler(CatchAllExceptionHandler())
skill = sb.create()


@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "my-tube-render"})


@app.route("/alexa", methods=["POST"])
def alexa_endpoint():
    resp = skill.invoke(
        request_envelope=skill.serializer.deserialize(
            request.data.decode("utf-8"),
            obj_type="ask_sdk_model.RequestEnvelope",
        ),
        context=None,
    )
    return jsonify(skill.serializer.serialize(resp))


@app.route("/stream/<video_id>.m4a", methods=["GET", "HEAD"])
def stream_audio(video_id):
    cached = STATE["stream_cache"].get(video_id)
    upstream_url = cached["url"] if cached else (search_youtube_audio(video_id) or {}).get("url")
    if not upstream_url:
        return Response("Not found", status=404)
    headers = {"User-Agent": "Mozilla/5.0"}
    if "Range" in request.headers:
        headers["Range"] = request.headers["Range"]
    up = requests.get(upstream_url, headers=headers, stream=True, timeout=15)
    rh = {"Content-Type": up.headers.get("Content-Type", "audio/mp4"), "Accept-Ranges": "bytes"}
    for k in ("Content-Length", "Content-Range"):
        if k in up.headers:
            rh[k] = up.headers[k]
    if request.method == "HEAD":
        return Response(status=up.status_code, headers=rh)
    return Response(
        stream_with_context(up.iter_content(chunk_size=65536)),
        status=up.status_code,
        headers=rh,
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="0.0.0.0", port=port, threaded=True)
