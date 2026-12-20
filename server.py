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
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("my-tube")
os.environ["PATH"] = (
    "/opt/render/.deno/bin"
    + os.pathsep
    + os.path.expanduser("~/.deno/bin")
    + os.pathsep
    + os.environ.get("PATH", "")
)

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
        ydl_opts["extractor_args"] = {
            "youtube": {"player_client": ["android_vr", "tv_embedded", "ios"]}
        }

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


MARKET_SYMBOLS = {
    "nifty": ("^NSEI", "Nifty 50", "INR"),
    "nifty 50": ("^NSEI", "Nifty 50", "INR"),
    "nifty fifty": ("^NSEI", "Nifty 50", "INR"),
    "bank nifty": ("^NSEBANK", "Bank Nifty", "INR"),
    "banknifty": ("^NSEBANK", "Bank Nifty", "INR"),
    "sensex": ("^BSESN", "Sensex", "INR"),
    "bitcoin": ("BTC-USD", "Bitcoin", "USD"),
    "btc": ("BTC-USD", "Bitcoin", "USD"),
    "ethereum": ("ETH-USD", "Ethereum", "USD"),
    "eth": ("ETH-USD", "Ethereum", "USD"),
    "solana": ("SOL-USD", "Solana", "USD"),
    "gold": ("GC=F", "Gold", "GOLD"),
    "sona": ("GC=F", "Gold", "GOLD"),
    "silver": ("SI=F", "Silver", "SILVER"),
    "chandi": ("SI=F", "Silver", "SILVER"),
}


def fetch_yahoo_quote(symbol: str):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?interval=1d&range=2d"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
    r.raise_for_status()
    meta = r.json()["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    pct = ((price - prev) / prev * 100) if (price and prev) else 0.0
    return price, pct


def format_market_speech(asset_key: str) -> str:
    key = (asset_key or "").strip().lower()
    if key in ("", "all", "market", "summary", "india"):
        parts = []
        for sym, label in [("^NSEI", "Nifty 50"), ("^NSEBANK", "Bank Nifty"), ("BTC-USD", "Bitcoin")]:
            try:
                p, pct = fetch_yahoo_quote(sym)
                sign = "up" if pct >= 0 else "down"
                unit = "dollars" if "USD" in sym else "points"
                parts.append(f"{label} is at {p:,.0f} {unit}, {sign} {abs(pct):.2f} percent.")
            except Exception:
                pass
        return " ".join(parts) if parts else "Sorry, I could not fetch live market rates right now."

    match = None
    for k, v in MARKET_SYMBOLS.items():
        if k in key:
            match = v
            break
    if not match:
        return "Please ask for Nifty, Bank Nifty, Sensex, Bitcoin, Ethereum, Gold, or Silver."

    sym, label, kind = match
    price, pct = fetch_yahoo_quote(sym)
    sign = "up" if pct >= 0 else "down"
    if kind == "GOLD":
        usdinr, _ = fetch_yahoo_quote("USDINR=X")
        inr_10g = price * usdinr / 31.1035 * 10
        return f"Gold is at {price:,.0f} dollars per ounce, about {inr_10g:,.0f} rupees per 10 grams, {sign} {abs(pct):.2f} percent."
    if kind == "SILVER":
        usdinr, _ = fetch_yahoo_quote("USDINR=X")
        inr_kg = price * usdinr / 31.1035 * 1000
        return f"Silver is at {price:.2f} dollars per ounce, about {inr_kg:,.0f} rupees per kilo, {sign} {abs(pct):.2f} percent."
    if kind == "USD":
        return f"{label} is at {price:,.0f} dollars, {sign} {abs(pct):.2f} percent."
    return f"{label} is at {price:,.0f} points, {sign} {abs(pct):.2f} percent."


class MarketLaunchHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("LaunchRequest")(handler_input)

    def handle(self, handler_input):
        try:
            summary = format_market_speech("all")
        except Exception:
            logger.exception("Market fetch failed")
            summary = "Welcome to Market Rate."
        return (
            handler_input.response_builder.speak(
                f"{summary} Ask me about Nifty, Bank Nifty, Sensex, Bitcoin, or Gold."
            )
            .ask("Which rate would you like to check?")
            .response
        )


class MarketRateIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("MarketRateIntent")(handler_input)

    def handle(self, handler_input):
        slots = handler_input.request_envelope.request.intent.slots or {}
        asset = slots.get("asset").value if slots.get("asset") and slots.get("asset").value else "all"
        try:
            speech = format_market_speech(asset)
        except Exception:
            logger.exception("Market rate error")
            speech = f"Sorry, I could not fetch the live rate for {asset} right now."
        return handler_input.response_builder.speak(speech).ask("Want to check another rate?").response


class MarketHelpHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        s = "Ask me for Nifty, Bank Nifty, Sensex, Bitcoin, Gold, or Silver."
        return handler_input.response_builder.speak(s).ask(s).response


class MarketStopHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return (
            is_intent_name("AMAZON.StopIntent")(handler_input)
            or is_intent_name("AMAZON.CancelIntent")(handler_input)
        )

    def handle(self, handler_input):
        return handler_input.response_builder.speak("Goodbye.").set_should_end_session(True).response


class MarketFallbackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input):
        s = "Say Nifty, Bank Nifty, Bitcoin, or Gold rate."
        return handler_input.response_builder.speak(s).ask(s).response


market_sb = SkillBuilder()
for h in [
    MarketLaunchHandler(),
    MarketRateIntentHandler(),
    MarketHelpHandler(),
    MarketStopHandler(),
    MarketFallbackHandler(),
    SessionEndedRequestHandler(),
]:
    market_sb.add_request_handler(h)
market_sb.add_exception_handler(CatchAllExceptionHandler())
market_skill = market_sb.create()


def ask_gemini(question: str, history: list) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return "Gemini API key is not configured yet on Render."
    sys_msg = (
        "You are a helpful voice assistant on Amazon Echo Dot. "
        "Reply in plain spoken sentences only (no markdown, no bullet points, no asterisks). "
        "Keep answers concise (under 65 words) unless asked for more detail. "
        "Never output Gujarati Unicode script because Alexa cannot read it; "
        "if the user asks in Gujarati or Hinglish, reply in simple Gujarati/Hinglish written in English letters, otherwise reply in English."
    )
    prompt_parts = [f"Instructions: {sys_msg}"]
    for turn in history[-4:]:
        prompt_parts.append(f"User: {turn['q']}\nAssistant: {turn['a']}")
    prompt_parts.append(f"User: {question}")
    full_prompt = "\n".join(prompt_parts)

    last_err = None
    for model_name in ("gemini-flash-latest", "gemma-4-26b-a4b-it"):
        gen_cfg = {"maxOutputTokens": 250}
        if "gemini" in model_name:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        payload = {
            "contents": [{"parts": [{"text": full_prompt}]}],
            "generationConfig": gen_cfg,
        }
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}",
            json=payload,
            timeout=6,
        )
        if r.status_code == 200:
            data = r.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return (text or "Sorry, I did not get a response.").replace("*", "").strip()
        last_err = f"{model_name}: HTTP {r.status_code}"
    raise RuntimeError(last_err or "All models failed")


class AiLaunchHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("LaunchRequest")(handler_input)

    def handle(self, handler_input):
        return (
            handler_input.response_builder.speak("Smart AI ready. Ask me anything.")
            .ask("What would you like to ask?")
            .response
        )


class AskAiIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AskAiIntent")(handler_input)

    def handle(self, handler_input):
        slots = handler_input.request_envelope.request.intent.slots or {}
        q = slots.get("question").value if slots.get("question") and slots.get("question").value else None
        if not q:
            return handler_input.response_builder.speak("Please ask your question.").ask("What is your question?").response
        attrs = handler_input.attributes_manager.session_attributes
        history = attrs.get("history", [])
        try:
            ans = ask_gemini(q, history)
            history.append({"q": q, "a": ans})
            attrs["history"] = history[-4:]
        except Exception:
            logger.exception("Gemini error")
            ans = "Sorry, I could not reach Gemini right now."
        return handler_input.response_builder.speak(ans).ask("Anything else?").response


class AiHelpHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        s = "Ask me any question, recipe, business idea, or translation."
        return handler_input.response_builder.speak(s).ask(s).response


class AiFallbackHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input):
        s = "Please say ask followed by your question."
        return handler_input.response_builder.speak(s).ask(s).response


ai_sb = SkillBuilder()
for h in [
    AiLaunchHandler(),
    AskAiIntentHandler(),
    AiHelpHandler(),
    MarketStopHandler(),
    AiFallbackHandler(),
    SessionEndedRequestHandler(),
]:
    ai_sb.add_request_handler(h)
ai_sb.add_exception_handler(CatchAllExceptionHandler())
ai_skill = ai_sb.create()


@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "services": ["my-tube", "market", "ai"]})


def _invoke_skill(target_skill):
    resp = target_skill.invoke(
        request_envelope=target_skill.serializer.deserialize(
            request.data.decode("utf-8"),
            obj_type="ask_sdk_model.RequestEnvelope",
        ),
        context=None,
    )
    return jsonify(target_skill.serializer.serialize(resp))


@app.route("/alexa", methods=["POST"])
def alexa_endpoint():
    return _invoke_skill(skill)


@app.route("/market", methods=["POST"])
def market_endpoint():
    return _invoke_skill(market_skill)


@app.route("/ai", methods=["POST"])
def ai_endpoint():
    return _invoke_skill(ai_skill)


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
