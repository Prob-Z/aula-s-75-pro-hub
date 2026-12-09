"""Non-blocking data providers for AULA S75 Pro Hub widgets (weather, rates, pomodoro, GIF, mirror, audio)."""

from __future__ import annotations

import bisect
import ctypes
import ctypes.wintypes as wt
import json
import math
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageGrab, ImageOps, ImageSequence

try:
    from .branding import APP_VERSION as _APP_VERSION
except Exception:  # pragma: no cover - standalone import fallback
    _APP_VERSION = "2.2.0"

SCREEN_W = 135
SCREEN_H = 240
_HTTP_TIMEOUT_SEC = 6.0
_HTTP_MAX_BYTES = 512 * 1024
_USER_AGENT = f"AulaS75ProHub/{_APP_VERSION}"

_WMO_TABLE: dict[int, tuple[str, str]] = {
    0: ("Ясно", "sun"),
    1: ("Малооблачно", "partly_cloudy"),
    2: ("Перем. обл.", "partly_cloudy"),
    3: ("Пасмурно", "cloud"),
    45: ("Туман", "fog"),
    48: ("Иней/Туман", "fog"),
    51: ("Морось", "rain"),
    53: ("Морось", "rain"),
    55: ("Морось", "rain"),
    56: ("Лед. морось", "rain"),
    57: ("Лед. морось", "rain"),
    61: ("Неб. дождь", "rain"),
    63: ("Дождь", "rain"),
    65: ("Сильн. дождь", "rain"),
    66: ("Лед. дождь", "rain"),
    67: ("Лед. дождь", "rain"),
    71: ("Неб. снег", "snow"),
    73: ("Снег", "snow"),
    75: ("Снегопад", "snow"),
    77: ("Снеж. зерна", "snow"),
    80: ("Ливень", "rain"),
    81: ("Ливень", "rain"),
    82: ("Сильн. лив.", "rain"),
    85: ("Снегопад", "snow"),
    86: ("Снегопад", "snow"),
    95: ("Гроза", "storm"),
    96: ("Гроза/Град", "storm"),
    99: ("Гроза/Град", "storm"),
}


def _wmo_to_condition(code: int) -> tuple[str, str]:
    """Map an Open-Meteo WMO weather code to ``(condition_label, icon_key)``."""
    return _WMO_TABLE.get(int(code), ("Облачно", "cloud"))


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _http_get_json(url: str, timeout: float = _HTTP_TIMEOUT_SEC) -> Any:
    """Fetch JSON over HTTP(S) with bounded size, user-agent, and safe SSL context."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
        },
    )
    ctx = ssl.create_default_context() if url.lower().startswith("https://") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read(_HTTP_MAX_BYTES)
    return json.loads(raw.decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# Weather Monitor (Open-Meteo + IP auto-location fallback)
# ---------------------------------------------------------------------------


@dataclass
class WeatherInfo:
    city: str = ""
    temp_c: float = 0.0
    feels_like_c: float = 0.0
    humidity: int = 0
    wind_kmh: float = 0.0
    weather_code: int = 0
    condition: str = "—"
    icon_key: str = "cloud"
    temp_min_c: float = 0.0
    temp_max_c: float = 0.0
    hourly: list[tuple[str, float, str]] = field(default_factory=list)
    updated_at: float = 0.0
    ok: bool = False
    error: str = ""


class WeatherMonitor:
    """Non-blocking background Open-Meteo weather monitor with cached offline fallback."""

    def __init__(self, city: str = "", poll_interval: float = 600.0) -> None:
        self._lock = threading.Lock()
        self._city_query: str = (city or "").strip()
        self._poll_interval: float = max(30.0, float(poll_interval))
        self._info = WeatherInfo(city=self._city_query or "Auto")
        self._coords_cache: dict[str, tuple[str, float, float]] = {}
        self._fetching: bool = False
        self._started: bool = False
        self._pending_refresh: bool = False
        self._generation: int = 0
        self._last_attempt: float = 0.0

    def set_city(self, city: str) -> None:
        """Update target city (empty string auto-detects via IP) and trigger async refresh."""
        clean = (city or "").strip()
        with self._lock:
            changed = clean != self._city_query
            self._city_query = clean
            self._generation += 1
            self._last_attempt = 0.0
            if changed:
                self._info = WeatherInfo(
                    city=clean or "Auto",
                    condition="Загрузка...",
                    icon_key="cloud",
                    ok=False,
                    error="",
                )
            if self._fetching:
                self._pending_refresh = True
                return
        self.refresh_now()

    def refresh_now(self) -> None:
        """Launch a background daemon fetch if one is not already running."""
        with self._lock:
            if self._fetching:
                self._pending_refresh = True
                return
            self._fetching = True
            self._started = True
            self._pending_refresh = False
            self._last_attempt = time.time()
            gen = self._generation
            city_query = self._city_query

        t = threading.Thread(
            target=self._fetch_worker,
            args=(gen, city_query),
            name="WeatherMonitorWorker",
            daemon=True,
        )
        t.start()

    def get_snapshot(self) -> WeatherInfo:
        """Return latest weather snapshot immediately without ever blocking the caller."""
        need_fetch = False
        now = time.time()
        with self._lock:
            if not self._started:
                need_fetch = True
            elif not self._fetching:
                interval = self._poll_interval if self._info.ok else min(60.0, self._poll_interval)
                if (now - self._last_attempt) >= interval:
                    need_fetch = True
            snap = WeatherInfo(
                city=self._info.city,
                temp_c=self._info.temp_c,
                feels_like_c=self._info.feels_like_c,
                humidity=self._info.humidity,
                wind_kmh=self._info.wind_kmh,
                weather_code=self._info.weather_code,
                condition=self._info.condition,
                icon_key=self._info.icon_key,
                temp_min_c=self._info.temp_min_c,
                temp_max_c=self._info.temp_max_c,
                hourly=list(self._info.hourly),
                updated_at=self._info.updated_at,
                ok=self._info.ok,
                error=self._info.error,
            )

        if need_fetch:
            self.refresh_now()
        return snap

    def _detect_location_by_ip(self) -> tuple[str, float, float]:
        # Primary: ipwho.is (HTTPS, keyless)
        try:
            data = _http_get_json("https://ipwho.is/", timeout=_HTTP_TIMEOUT_SEC)
            if isinstance(data, dict) and data.get("success", True):
                lat = data.get("latitude")
                lon = data.get("longitude")
                city = str(data.get("city") or "").strip()
                if lat is not None and lon is not None:
                    return city or "Moscow", float(lat), float(lon)
        except Exception:
            pass

        # Fallback: ip-api.com (keyless)
        try:
            data = _http_get_json(
                "http://ip-api.com/json/?fields=status,city,lat,lon",
                timeout=_HTTP_TIMEOUT_SEC,
            )
            if isinstance(data, dict) and data.get("status") == "success":
                lat = data.get("lat")
                lon = data.get("lon")
                city = str(data.get("city") or "").strip()
                if lat is not None and lon is not None:
                    return city or "Moscow", float(lat), float(lon)
        except Exception:
            pass

        return "Moscow", 55.7558, 37.6173

    def _geocode_city(self, city_name: str) -> tuple[str, float, float]:
        cache_key = city_name.lower()
        with self._lock:
            cached = self._coords_cache.get(cache_key)
        if cached is not None:
            return cached

        for lang in ("ru", "en"):
            q = urllib.parse.quote(city_name)
            url = (
                f"https://geocoding-api.open-meteo.com/v1/search"
                f"?name={q}&count=1&language={lang}&format=json"
            )
            data = _http_get_json(url, timeout=_HTTP_TIMEOUT_SEC)
            results = data.get("results") if isinstance(data, dict) else None
            if results:
                first = results[0]
                lat_raw = first.get("latitude")
                lon_raw = first.get("longitude")
                if lat_raw is not None and lon_raw is not None:
                    resolved_name = str(first.get("name") or city_name)
                    lat = float(lat_raw)
                    lon = float(lon_raw)
                    res = (resolved_name, lat, lon)
                    with self._lock:
                        self._coords_cache[cache_key] = res
                    return res

        if cache_key in ("moscow", "москва"):
            return "Moscow", 55.7558, 37.6173
        raise ValueError(f"City not found: {city_name}")

    def _fetch_open_meteo(self, city_query: str) -> WeatherInfo:
        if not city_query:
            resolved_city, lat, lon = self._detect_location_by_ip()
        else:
            resolved_city, lat, lon = self._geocode_city(city_query)

        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat:.4f}&longitude={lon:.4f}"
            "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
            "&hourly=temperature_2m,weather_code"
            "&daily=temperature_2m_max,temperature_2m_min"
            "&timezone=auto&forecast_days=2"
        )
        data = _http_get_json(url, timeout=_HTTP_TIMEOUT_SEC)
        if not isinstance(data, dict) or not isinstance(data.get("current"), dict):
            raise ValueError("Invalid Open-Meteo forecast payload")

        cur = data["current"]
        temp_c = _safe_float(cur.get("temperature_2m"), 0.0)
        feels_like_c = _safe_float(cur.get("apparent_temperature"), temp_c)
        humidity = _safe_int(cur.get("relative_humidity_2m"), 0)
        wind_kmh = _safe_float(cur.get("wind_speed_10m"), 0.0)
        weather_code = _safe_int(cur.get("weather_code"), 0)
        condition, icon_key = _wmo_to_condition(weather_code)

        daily = data.get("daily")
        if not isinstance(daily, dict):
            daily = {}
        d_min = daily.get("temperature_2m_min") or []
        d_max = daily.get("temperature_2m_max") or []
        temp_min_c = _safe_float(d_min[0], temp_c) if d_min else temp_c
        temp_max_c = _safe_float(d_max[0], temp_c) if d_max else temp_c

        hourly_list: list[tuple[str, float, str]] = []
        hourly = data.get("hourly")
        if not isinstance(hourly, dict):
            hourly = {}
        h_times = hourly.get("time") or []
        h_temps = hourly.get("temperature_2m") or []
        h_codes = hourly.get("weather_code") or []

        cur_time_str = str(cur.get("time") or "")
        cur_hour_prefix = cur_time_str[:13]  # "YYYY-MM-DDTHH"
        start_idx = 0
        if cur_hour_prefix:
            for idx, ts in enumerate(h_times):
                if str(ts).startswith(cur_hour_prefix):
                    start_idx = idx
                    break

        n_h = min(len(h_times), len(h_temps), len(h_codes))
        # Pick up to 4 upcoming 3-hour forecast slots (+3h, +6h, +9h, +12h), falling back to +1h steps.
        step = 3 if (start_idx + 12) < n_h else 1
        for k in range(1, 5):
            idx = start_idx + k * step
            if idx >= n_h:
                break
            h_temp_raw = h_temps[idx]
            if h_temp_raw is None:
                continue
            ts_str = str(h_times[idx] or "")
            hh_mm = f"{ts_str[11:13]}:00" if len(ts_str) >= 13 else ts_str
            _, h_icon = _wmo_to_condition(_safe_int(h_codes[idx], weather_code))
            hourly_list.append((hh_mm, _safe_float(h_temp_raw, temp_c), h_icon))

        return WeatherInfo(
            city=resolved_city,
            temp_c=temp_c,
            feels_like_c=feels_like_c,
            humidity=max(0, min(100, humidity)),
            wind_kmh=max(0.0, wind_kmh),
            weather_code=weather_code,
            condition=condition,
            icon_key=icon_key,
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            hourly=hourly_list[:4],
            updated_at=time.time(),
            ok=True,
            error="",
        )

    def _fetch_worker(self, gen: int, city_query: str) -> None:
        new_info: WeatherInfo | None = None
        err_msg = ""
        try:
            new_info = self._fetch_open_meteo(city_query)
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__

        retrigger = False
        with self._lock:
            self._fetching = False
            self._last_attempt = time.time()
            if gen == self._generation:
                if new_info is not None:
                    self._info = new_info
                else:
                    # Graceful offline cached fallback: keep previously fetched weather values if valid.
                    if self._info.ok:
                        self._info.error = err_msg
                    else:
                        self._info.ok = False
                        self._info.error = err_msg
                        if not self._info.city:
                            self._info.city = city_query or "Moscow"
            if self._pending_refresh or gen != self._generation:
                self._pending_refresh = False
                retrigger = True

        if retrigger:
            self.refresh_now()


# ---------------------------------------------------------------------------
# Market Rates Monitor (USD/EUR -> RUB + BTC/ETH -> USD)
# ---------------------------------------------------------------------------


@dataclass
class MarketRatesInfo:
    usd_rub: float = 0.0
    eur_rub: float = 0.0
    btc_usd: float = 0.0
    eth_usd: float = 0.0
    btc_change_24h: float = 0.0
    eth_change_24h: float = 0.0
    updated_at: float = 0.0
    ok: bool = False
    error: str = ""


class RatesMonitor:
    """Non-blocking background FX & crypto rates monitor."""

    def __init__(self, poll_interval: float = 300.0) -> None:
        self._lock = threading.Lock()
        self._poll_interval = max(30.0, float(poll_interval))
        self._info = MarketRatesInfo()
        self._fetching: bool = False
        self._started: bool = False
        self._last_attempt: float = 0.0

    def refresh_now(self) -> None:
        """Start a background daemon fetch if not already running."""
        with self._lock:
            if self._fetching:
                return
            self._fetching = True
            self._started = True
            self._last_attempt = time.time()

        threading.Thread(
            target=self._fetch_worker,
            name="RatesMonitorWorker",
            daemon=True,
        ).start()

    def get_snapshot(self) -> MarketRatesInfo:
        """Return latest FX/crypto rates without blocking."""
        need_fetch = False
        now = time.time()
        with self._lock:
            if not self._started:
                need_fetch = True
            elif not self._fetching:
                interval = self._poll_interval if self._info.ok else min(60.0, self._poll_interval)
                if (now - self._last_attempt) >= interval:
                    need_fetch = True
            snap = MarketRatesInfo(
                usd_rub=self._info.usd_rub,
                eur_rub=self._info.eur_rub,
                btc_usd=self._info.btc_usd,
                eth_usd=self._info.eth_usd,
                btc_change_24h=self._info.btc_change_24h,
                eth_change_24h=self._info.eth_change_24h,
                updated_at=self._info.updated_at,
                ok=self._info.ok,
                error=self._info.error,
            )

        if need_fetch:
            self.refresh_now()
        return snap

    @staticmethod
    def _fetch_fx() -> tuple[float, float]:
        data = _http_get_json("https://open.er-api.com/v6/latest/USD", timeout=_HTTP_TIMEOUT_SEC)
        rates = data.get("rates") if isinstance(data, dict) else None
        if not isinstance(rates, dict) or rates.get("RUB") is None or rates.get("EUR") is None:
            raise ValueError("Invalid FX response")
        usd_rub = float(rates["RUB"])
        eur_per_usd = float(rates["EUR"])
        if eur_per_usd <= 0.0:
            raise ValueError("Invalid EUR rate")
        eur_rub = usd_rub / eur_per_usd
        return usd_rub, eur_rub

    @staticmethod
    def _fetch_crypto() -> tuple[float, float, float, float]:
        try:
            url = (
                "https://api.coingecko.com/api/v3/simple/price"
                "?ids=bitcoin,ethereum&vs_currencies=usd&include_24hr_change=true"
            )
            data = _http_get_json(url, timeout=_HTTP_TIMEOUT_SEC)
            if isinstance(data, dict):
                btc = data.get("bitcoin") or {}
                eth = data.get("ethereum") or {}
                if (
                    isinstance(btc, dict)
                    and isinstance(eth, dict)
                    and btc.get("usd") is not None
                    and eth.get("usd") is not None
                ):
                    return (
                        float(btc["usd"]),
                        float(eth["usd"]),
                        _safe_float(btc.get("usd_24h_change"), 0.0),
                        _safe_float(eth.get("usd_24h_change"), 0.0),
                    )
        except Exception:
            pass

        # Fallback to Binance public 24hr ticker if CoinGecko is rate-limited (HTTP 429)
        b_url = 'https://api.binance.com/api/v3/ticker/24hr?symbols=%5B%22BTCUSDT%22,%22ETHUSDT%22%5D'
        items = _http_get_json(b_url, timeout=_HTTP_TIMEOUT_SEC)
        if not isinstance(items, list):
            raise ValueError("Invalid crypto fallback response")
        by_sym = {str(it.get("symbol", "")): it for it in items if isinstance(it, dict)}
        btc_it = by_sym.get("BTCUSDT")
        eth_it = by_sym.get("ETHUSDT")
        if (
            not btc_it
            or not eth_it
            or btc_it.get("lastPrice") is None
            or eth_it.get("lastPrice") is None
        ):
            raise ValueError("Missing BTC/ETH ticker")
        return (
            float(btc_it["lastPrice"]),
            float(eth_it["lastPrice"]),
            _safe_float(btc_it.get("priceChangePercent"), 0.0),
            _safe_float(eth_it.get("priceChangePercent"), 0.0),
        )

    def _fetch_worker(self) -> None:
        errors: list[str] = []
        fx_vals: tuple[float, float] | None = None
        crypto_vals: tuple[float, float, float, float] | None = None

        try:
            fx_vals = self._fetch_fx()
        except Exception as exc:
            errors.append(f"FX: {exc}")

        try:
            crypto_vals = self._fetch_crypto()
        except Exception as exc:
            errors.append(f"Crypto: {exc}")

        with self._lock:
            self._fetching = False
            self._last_attempt = time.time()
            if fx_vals is not None:
                self._info.usd_rub, self._info.eur_rub = fx_vals
            if crypto_vals is not None:
                (
                    self._info.btc_usd,
                    self._info.eth_usd,
                    self._info.btc_change_24h,
                    self._info.eth_change_24h,
                ) = crypto_vals

            if fx_vals is not None or crypto_vals is not None:
                self._info.updated_at = time.time()
                self._info.ok = True
                self._info.error = "; ".join(errors)
            else:
                self._info.error = "; ".join(errors) or "Network error"


# ---------------------------------------------------------------------------
# Pomodoro & Stopwatch Timer
# ---------------------------------------------------------------------------


@dataclass
class PomodoroSnapshot:
    mode: str = "work"
    running: bool = False
    remaining_sec: float = 1500.0
    total_sec: float = 1500.0
    elapsed_sec: float = 0.0
    completed_sessions: int = 0
    finished_flash: bool = False


class PomodoroTimer:
    """Thread-safe monotonic Pomodoro countdown & stopwatch timer."""

    VALID_MODES = ("work", "short_break", "long_break", "stopwatch")

    def __init__(
        self,
        work_min: int = 25,
        short_break_min: int = 5,
        long_break_min: int = 15,
    ) -> None:
        self._lock = threading.Lock()
        self._durations_min: dict[str, int] = {
            "work": max(1, min(180, int(work_min))),
            "short_break": max(1, min(180, int(short_break_min))),
            "long_break": max(1, min(180, int(long_break_min))),
        }
        self._mode: str = "work"
        self._running: bool = False
        self._accum_elapsed: float = 0.0
        self._started_at: float = 0.0
        self._completed_sessions: int = 0
        self._finished_flash: bool = False

    def _mode_total_sec(self) -> float:
        if self._mode == "stopwatch":
            return 0.0
        return float(self._durations_min.get(self._mode, 25) * 60)

    def _current_elapsed_locked(self, now: float) -> float:
        if self._running:
            return max(0.0, self._accum_elapsed + (now - self._started_at))
        return max(0.0, self._accum_elapsed)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            total = self._mode_total_sec()
            if self._mode != "stopwatch" and (self._finished_flash or self._accum_elapsed >= total):
                self._accum_elapsed = 0.0
            self._finished_flash = False
            self._started_at = time.monotonic()
            self._running = True

    def pause(self) -> None:
        with self._lock:
            if not self._running:
                return
            now = time.monotonic()
            self._accum_elapsed = self._current_elapsed_locked(now)
            self._running = False

    def toggle(self) -> None:
        with self._lock:
            is_running = self._running
        if is_running:
            self.pause()
        else:
            self.start()

    def reset(self) -> None:
        with self._lock:
            self._running = False
            self._accum_elapsed = 0.0
            self._started_at = 0.0
            self._finished_flash = False

    def set_mode(self, mode: str) -> None:
        m = str(mode or "").strip().lower()
        if m not in self.VALID_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected one of {self.VALID_MODES}")
        with self._lock:
            self._mode = m
            self._running = False
            self._accum_elapsed = 0.0
            self._started_at = 0.0
            self._finished_flash = False

    def set_durations(self, work_min: int, short_break_min: int, long_break_min: int) -> None:
        with self._lock:
            self._durations_min["work"] = max(1, min(180, int(work_min)))
            self._durations_min["short_break"] = max(1, min(180, int(short_break_min)))
            self._durations_min["long_break"] = max(1, min(180, int(long_break_min)))
            if self._mode != "stopwatch":
                total = self._mode_total_sec()
                if self._accum_elapsed > total:
                    self._accum_elapsed = total

    def get_snapshot(self) -> PomodoroSnapshot:
        with self._lock:
            now = time.monotonic()
            total = self._mode_total_sec()
            elapsed = self._current_elapsed_locked(now)

            if self._mode == "stopwatch":
                return PomodoroSnapshot(
                    mode=self._mode,
                    running=self._running,
                    remaining_sec=0.0,
                    total_sec=0.0,
                    elapsed_sec=elapsed,
                    completed_sessions=self._completed_sessions,
                    finished_flash=False,
                )

            if self._running and elapsed >= total:
                elapsed = total
                self._accum_elapsed = total
                self._running = False
                if not self._finished_flash:
                    self._finished_flash = True
                    if self._mode == "work":
                        self._completed_sessions += 1

            remaining = max(0.0, total - elapsed)
            return PomodoroSnapshot(
                mode=self._mode,
                running=self._running,
                remaining_sec=remaining,
                total_sec=total,
                elapsed_sec=min(total, elapsed),
                completed_sessions=self._completed_sessions,
                finished_flash=self._finished_flash,
            )


# ---------------------------------------------------------------------------
# Custom GIF / Image Player
# ---------------------------------------------------------------------------


class CustomGifPlayer:
    """Thread-safe GIF / WebP / static image player scaled to 135x240 RGB."""

    MAX_FRAMES = 180

    def __init__(self, max_frames: int = MAX_FRAMES) -> None:
        self._lock = threading.Lock()
        self._max_frames = max(1, int(max_frames))
        self._frames: list[Image.Image] = []
        self._delays: list[float] = []
        self._cum_delays: list[float] = []
        self._total_duration: float = 0.0
        self._start_ts: float = time.monotonic()
        self._filename: str = ""

    @staticmethod
    def _resize_frame(frame: Image.Image, fit_mode: str = "cover") -> Image.Image:
        rgba = frame.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
        comp = Image.alpha_composite(bg, rgba).convert("RGB")
        resampling = getattr(Image, "Resampling", Image).LANCZOS

        if fit_mode == "fit":
            canvas = Image.new("RGB", (SCREEN_W, SCREEN_H), (0, 0, 0))
            contained = ImageOps.contain(comp, (SCREEN_W, SCREEN_H), method=resampling)
            ox = (SCREEN_W - contained.width) // 2
            oy = (SCREEN_H - contained.height) // 2
            canvas.paste(contained, (ox, oy))
            return canvas

        return ImageOps.fit(comp, (SCREEN_W, SCREEN_H), method=resampling)

    def load_file(self, path: str, fit_mode: str = "cover") -> tuple[bool, str]:
        """Load .gif/.webp/.png/.jpg/.bmp into capped 135x240 RGB frames + per-frame delays."""
        p = Path(path)
        if not p.is_file():
            return False, f"File not found: {path}"

        try:
            with Image.open(p) as im:
                n_total = max(1, int(getattr(im, "n_frames", 1)))
                stride = max(1.0, n_total / float(self._max_frames)) if n_total > self._max_frames else 1.0

                raw_frames: list[Image.Image] = []
                delays: list[float] = []

                if n_total == 1:
                    raw_frames.append(self._resize_frame(im, fit_mode=fit_mode))
                    delays.append(0.1)
                else:
                    target_indices = (
                        {int(round(i * stride)) for i in range(self._max_frames)}
                        if stride > 1.0
                        else None
                    )
                    for idx, frame in enumerate(ImageSequence.Iterator(im)):
                        if target_indices is not None and idx not in target_indices:
                            continue
                        dur_ms = frame.info.get("duration", im.info.get("duration", 80))
                        try:
                            dur_sec = float(dur_ms) / 1000.0
                        except (TypeError, ValueError):
                            dur_sec = 0.08
                        if dur_sec <= 0.0:
                            dur_sec = 0.08
                        dur_sec = max(0.02, min(5.0, dur_sec * stride))
                        raw_frames.append(self._resize_frame(frame, fit_mode=fit_mode))
                        delays.append(dur_sec)
                        if len(raw_frames) >= self._max_frames:
                            break

                if not raw_frames:
                    return False, "No decodable frames found in media file"

                cum: list[float] = []
                acc = 0.0
                for d in delays:
                    acc += d
                    cum.append(acc)

                with self._lock:
                    self._frames = raw_frames
                    self._delays = delays
                    self._cum_delays = cum
                    self._total_duration = max(0.02, acc)
                    self._start_ts = time.monotonic()
                    self._filename = p.name

                return True, f"Loaded {p.name} ({len(raw_frames)} frame{'s' if len(raw_frames) != 1 else ''})"
        except Exception as exc:
            return False, f"Failed to load media: {exc}"

    def get_current_frame(self) -> Image.Image | None:
        """Return the current 135x240 RGB frame according to elapsed animation time."""
        with self._lock:
            if not self._frames:
                return None
            if len(self._frames) == 1:
                return self._frames[0]
            elapsed = (time.monotonic() - self._start_ts) % self._total_duration
            idx = bisect.bisect_right(self._cum_delays, elapsed)
            if idx >= len(self._frames):
                idx = len(self._frames) - 1
            return self._frames[idx]

    def has_media(self) -> bool:
        with self._lock:
            return len(self._frames) > 0

    def frame_count(self) -> int:
        with self._lock:
            return len(self._frames)

    def filename(self) -> str:
        with self._lock:
            return self._filename

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()
            self._delays.clear()
            self._cum_delays.clear()
            self._total_duration = 0.0
            self._filename = ""


# ---------------------------------------------------------------------------
# Live Screen Mirror Capture (portrait 9:16 + rotated landscape 16:9)
# ---------------------------------------------------------------------------


class ScreenMirrorCapture:
    """Captures the desktop screen cleanly scaled to 135x240 RGB (portrait or 16:9 rotated landscape)."""

    _CURSOR_W = 270
    _CURSOR_H = 480
    _CURSOR_LANDSCAPE_W = 480
    _CURSOR_LANDSCAPE_H = 270

    @staticmethod
    def _get_cursor_pos() -> tuple[int, int] | None:
        if sys.platform != "win32":
            return None
        try:
            pt = wt.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return int(pt.x), int(pt.y)
        except Exception:
            pass
        return None

    @staticmethod
    def _get_virtual_screen_bounds() -> tuple[int, int, int, int] | None:
        if sys.platform != "win32":
            return None
        try:
            u32 = ctypes.windll.user32
            vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
            vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
            vw = int(u32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
            vh = int(u32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
            if vw > 0 and vh > 0:
                return vx, vy, vx + vw, vy + vh
        except Exception:
            pass
        return None

    @staticmethod
    def _rotate_landscape_to_tft(land: Image.Image, rot: int, resampling: Any) -> Image.Image:
        """Rotate a 240x135 landscape frame to exact 135x240 RGB TFT orientation.

        PIL ``ROTATE_270`` rotates 90 deg clockwise; ``ROTATE_90`` rotates 90 deg CCW.
        """
        transpose_enum = getattr(Image, "Transpose", Image)
        if rot == 270:
            out = land.transpose(transpose_enum.ROTATE_90)
        else:
            out = land.transpose(transpose_enum.ROTATE_270)
        if out.mode != "RGB":
            out = out.convert("RGB")
        if out.size != (SCREEN_W, SCREEN_H):
            out = out.resize((SCREEN_W, SCREEN_H), resampling)
        return out

    def capture_frame(self, mode: str = "center", rotate: int = 0) -> Image.Image | None:
        """Capture and scale desktop frame to 135x240 RGB.

        Modes: ``center``, ``fit``, ``cursor``, plus landscape aliases
        (``landscape``, ``landscape_90``, ``rotated``).
        Rotation: ``0`` (portrait), ``90`` (90 deg CW 16:9), or ``270`` (90 deg CCW 16:9).
        """
        try:
            raw_rot = int(rotate) % 360
        except (TypeError, ValueError):
            raw_rot = 0
        if raw_rot == 0:
            rot = 0
        elif raw_rot == 270:
            rot = 270
        else:
            rot = 90

        m = str(mode or "center").strip().lower()
        if m in ("landscape", "landscape_90", "rotated"):
            m = "fit"
            if rot == 0:
                rot = 90

        resampling = getattr(Image, "Resampling", Image).BILINEAR

        try:
            if rot in (90, 270):
                target_w, target_h = SCREEN_H, SCREEN_W  # (240, 135) exact 16:9
                if m == "cursor":
                    pos = self._get_cursor_pos()
                    if pos is not None:
                        cx, cy = pos
                        box_w = self._CURSOR_LANDSCAPE_W
                        box_h = self._CURSOR_LANDSCAPE_H
                        x0 = cx - box_w // 2
                        y0 = cy - box_h // 2
                        x1 = x0 + box_w
                        y1 = y0 + box_h

                        vbounds = self._get_virtual_screen_bounds()
                        if vbounds is not None:
                            vx0, vy0, vx1, vy1 = vbounds
                            if x0 < vx0:
                                x0, x1 = vx0, min(vx1, vx0 + box_w)
                            if x1 > vx1:
                                x1, x0 = vx1, max(vx0, vx1 - box_w)
                            if y0 < vy0:
                                y0, y1 = vy0, min(vy1, vy0 + box_h)
                            if y1 > vy1:
                                y1, y0 = vy1, max(vy0, vy1 - box_h)

                        try:
                            shot = ImageGrab.grab(bbox=(x0, y0, x1, y1), all_screens=True)
                            land = shot.convert("RGB").resize((target_w, target_h), resampling)
                            return self._rotate_landscape_to_tft(land, rot, resampling)
                        except Exception:
                            pass

                shot = ImageGrab.grab()
                if shot is None:
                    return None
                rgb = shot.convert("RGB")
                sw, sh = rgb.size
                if sw <= 0 or sh <= 0:
                    return None

                if m == "fit":
                    canvas = Image.new("RGB", (target_w, target_h), (8, 12, 20))
                    contained = ImageOps.contain(rgb, (target_w, target_h), method=resampling)
                    ox = (target_w - contained.width) // 2
                    oy = (target_h - contained.height) // 2
                    canvas.paste(contained, (ox, oy))
                    return self._rotate_landscape_to_tft(canvas, rot, resampling)

                if m == "cursor":
                    pos = self._get_cursor_pos()
                    if pos is not None:
                        cx, cy = pos
                        cw = min(sw, self._CURSOR_LANDSCAPE_W)
                        ch = min(sh, self._CURSOR_LANDSCAPE_H)
                        x0 = max(0, min(sw - cw, cx - cw // 2))
                        y0 = max(0, min(sh - ch, cy - ch // 2))
                        cropped = rgb.crop((x0, y0, x0 + cw, y0 + ch))
                        land = cropped.resize((target_w, target_h), resampling)
                        return self._rotate_landscape_to_tft(land, rot, resampling)

                # "center" when rotated 90/270: edge-to-edge 16:9 fit (ideal for ultrawide monitors)
                land = ImageOps.fit(rgb, (target_w, target_h), method=resampling)
                return self._rotate_landscape_to_tft(land, rot, resampling)

            # Portrait mode (rot == 0)
            if m == "cursor":
                pos = self._get_cursor_pos()
                if pos is not None:
                    cx, cy = pos
                    half_w = self._CURSOR_W // 2
                    half_h = self._CURSOR_H // 2
                    x0 = cx - half_w
                    y0 = cy - half_h
                    x1 = x0 + self._CURSOR_W
                    y1 = y0 + self._CURSOR_H

                    vbounds = self._get_virtual_screen_bounds()
                    if vbounds is not None:
                        vx0, vy0, vx1, vy1 = vbounds
                        if x0 < vx0:
                            x0, x1 = vx0, min(vx1, vx0 + self._CURSOR_W)
                        if x1 > vx1:
                            x1, x0 = vx1, max(vx0, vx1 - self._CURSOR_W)
                        if y0 < vy0:
                            y0, y1 = vy0, min(vy1, vy0 + self._CURSOR_H)
                        if y1 > vy1:
                            y1, y0 = vy1, max(vy0, vy1 - self._CURSOR_H)

                    try:
                        shot = ImageGrab.grab(bbox=(x0, y0, x1, y1), all_screens=True)
                        return shot.convert("RGB").resize((SCREEN_W, SCREEN_H), resampling)
                    except Exception:
                        pass

            shot = ImageGrab.grab()
            if shot is None:
                return None
            rgb = shot.convert("RGB")
            sw, sh = rgb.size
            if sw <= 0 or sh <= 0:
                return None

            if m == "fit":
                canvas = Image.new("RGB", (SCREEN_W, SCREEN_H), (8, 12, 20))
                contained = ImageOps.contain(rgb, (SCREEN_W, SCREEN_H), method=resampling)
                ox = (SCREEN_W - contained.width) // 2
                oy = (SCREEN_H - contained.height) // 2
                canvas.paste(contained, (ox, oy))
                return canvas

            if m == "cursor":
                pos = self._get_cursor_pos()
                if pos is not None:
                    cx, cy = pos
                    cw = min(sw, self._CURSOR_W)
                    ch = min(sh, self._CURSOR_H)
                    x0 = max(0, min(sw - cw, cx - cw // 2))
                    y0 = max(0, min(sh - ch, cy - ch // 2))
                    cropped = rgb.crop((x0, y0, x0 + cw, y0 + ch))
                    return cropped.resize((SCREEN_W, SCREEN_H), resampling)

            # Default "center": 9:16 (135:240) center crop
            target_ratio = SCREEN_W / float(SCREEN_H)
            src_ratio = sw / float(sh)
            if src_ratio > target_ratio:
                crop_h = sh
                crop_w = max(1, int(round(sh * target_ratio)))
            else:
                crop_w = sw
                crop_h = max(1, int(round(sw / target_ratio)))
            x0 = max(0, (sw - crop_w) // 2)
            y0 = max(0, (sh - crop_h) // 2)
            cropped = rgb.crop((x0, y0, x0 + crop_w, y0 + crop_h))
            return cropped.resize((SCREEN_W, SCREEN_H), resampling)
        except Exception:
            return None


# ---------------------------------------------------------------------------
# Audio Visualizer Source (optional pycaw CoreAudio peak + procedural spectrum)
# ---------------------------------------------------------------------------


class AudioVisualizerSource:
    """Produces smooth 0..1 spectrum bars via optional Windows CoreAudio peak or beat-reactive synth."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._levels: list[float] = []
        self._last_ts: float = time.monotonic()
        self._pycaw_ready: bool = False
        self._pycaw_disabled: bool = False
        self._pycaw_retry_after: float = 0.0
        self._meter: Any = None

    def _poll_pycaw_peak(self) -> float | None:
        if self._pycaw_disabled or sys.platform != "win32":
            return None

        if not self._pycaw_ready:
            now = time.monotonic()
            if now < self._pycaw_retry_after:
                return None
            try:
                from comtypes import CLSCTX_ALL  # type: ignore[import-not-found]
                from pycaw.pycaw import AudioUtilities, IAudioMeterInformation  # type: ignore[import-not-found]
            except ImportError:
                self._pycaw_disabled = True
                return None
            try:
                speakers = AudioUtilities.GetSpeakers()
                if speakers is None:
                    self._pycaw_ready = False
                    self._meter = None
                    self._pycaw_retry_after = time.monotonic() + 15.0
                    return None
                iface = speakers.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
                self._meter = iface.QueryInterface(IAudioMeterInformation)
                self._pycaw_ready = True
            except Exception:
                self._pycaw_ready = False
                self._meter = None
                self._pycaw_retry_after = time.monotonic() + 15.0
                return None

        try:
            peak = float(self._meter.GetPeakValue())
            return max(0.0, min(1.0, peak))
        except Exception:
            self._pycaw_ready = False
            self._meter = None
            self._pycaw_retry_after = time.monotonic() + 15.0
            return None

    def get_bars(
        self,
        n_bars: int = 16,
        playing: bool = True,
        track_seed: str = "",
    ) -> list[float]:
        """Return ``n_bars`` smoothed levels in ``[0.0, 1.0]`` with gravity/peak decay."""
        count = max(1, int(n_bars))
        now = time.monotonic()

        with self._lock:
            dt = max(0.005, min(0.15, now - self._last_ts))
            self._last_ts = now
            if len(self._levels) != count:
                self._levels = [0.08] * count

            live_peak = self._poll_pycaw_peak()
            seed_val = zlib.crc32((track_seed or "aula-s75").encode("utf-8")) & 0xFFFFFFFF
            bpm_hz = 1.75 + ((seed_val % 90) / 100.0)  # ~105..159 BPM beat pulse
            phase_base = (seed_val % 360) * (math.pi / 180.0)

            targets: list[float] = []
            if playing or (live_peak is not None and live_peak > 0.01):
                beat = 0.5 + 0.5 * math.sin(now * bpm_hz * math.tau + phase_base)
                kick = pow(beat, 2.4)
                sub_beat = 0.5 + 0.5 * math.sin(now * bpm_hz * 0.5 * math.tau + phase_base * 0.7)

                use_live = live_peak is not None and live_peak > 0.008
                energy = (0.28 + 0.72 * min(1.0, (live_peak or 0.0) * 1.45)) if use_live else (0.58 + 0.42 * kick)

                for i in range(count):
                    pos = i / float(max(1, count - 1))  # 0.0 (bass) -> 1.0 (treble)
                    # Bass-weighted EQ envelope with melodic mid/treble harmonics
                    bass_env = (1.0 - pos) ** 1.35 * (0.45 + 0.55 * kick)
                    mid_env = math.exp(-((pos - 0.45) ** 2) / 0.11) * (
                        0.45 + 0.55 * abs(math.sin(now * (2.6 + pos * 3.1) + i * 0.65 + phase_base))
                    )
                    hi_env = (pos ** 1.2) * (
                        0.30 + 0.70 * abs(math.sin(now * (5.2 + pos * 4.5) + i * 1.3 + phase_base * 1.7))
                    )
                    wave = (0.55 * bass_env + 0.52 * mid_env + 0.36 * hi_env) * (0.72 + 0.28 * sub_beat)
                    target = max(0.06, min(1.0, wave * energy * 1.35))
                    targets.append(target)
            else:
                # Gentle ambient idle wave when paused/stopped
                for i in range(count):
                    pos = i / float(max(1, count - 1))
                    idle = 0.06 + 0.06 * (0.5 + 0.5 * math.sin(now * 1.8 + pos * math.tau))
                    targets.append(idle)

            # Fast attack, smooth gravity decay
            decay_rate = 2.6 * dt
            attack_alpha = min(1.0, 18.0 * dt)
            out: list[float] = []
            for i in range(count):
                cur = self._levels[i]
                tgt = targets[i]
                if tgt >= cur:
                    nxt = cur + (tgt - cur) * attack_alpha
                else:
                    nxt = max(tgt, cur - decay_rate)
                nxt = max(0.0, min(1.0, nxt))
                self._levels[i] = nxt
                out.append(nxt)

            return out
