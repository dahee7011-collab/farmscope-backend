"""
팜스코프 백엔드 서버 v2
- 팜맵 API (토양·병해충) + 기상청 단기예보 API 통합
- API 키 서버 보관 — 농업인은 키 입력 불필요
- PNU 기반 자동 좌표 변환 → 기상청 격자 호출
- TTL 캐시로 트래픽 절약
"""

import os, time, math, asyncio
from datetime import datetime, timedelta
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

load_dotenv()

# ── 설정 ──────────────────────────────────────────────────
API_KEY = os.getenv("API_KEY", "")  # 팜맵 + 기상청 공통 인증키

ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "*").split(",")
DEBUG           = os.getenv("DEBUG", "false").lower() == "true"

TTL = {
    "soil":    int(os.getenv("CACHE_TTL_SOIL",    604800)),  # 7일
    "weather": int(os.getenv("CACHE_TTL_WEATHER",   3600)),  # 1시간
    "pest":    int(os.getenv("CACHE_TTL_PEST",      1800)),  # 30분
    "farmmap": int(os.getenv("CACHE_TTL_FARMMAP",  86400)),  # 1일
}

FARMMAP_BASE = "http://apis.data.go.kr/B552895/rest/farmmap"
KMA_BASE     = "http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
NCPMS_BASE   = "http://apis.data.go.kr/1390804/NcpmsService2/NcpmsService2"

# 작물 key → NCPMS 작물 코드 매핑
NCPMS_CROP_CODE = {
    "rice":"0100","barley":"0102","soybean":"0103",
    "cabbage":"0201","radish":"0202","pepper":"0203",
    "garlic":"0204","onion":"0205","potato":"0206",
    "sweetpotato":"0207","watermelon":"0208",
    "apple":"0301","pear":"0302","grape":"0303",
    "strawberry":"0401",
}

# ── 인메모리 캐시 ──────────────────────────────────────────
_cache: dict = {}

def cache_get(key: str):
    e = _cache.get(key)
    return e["data"] if e and e["expires"] > time.time() else None

def cache_set(key: str, data, ttl: int):
    _cache[key] = {"data": data, "expires": time.time() + ttl}

# ── PNU 파싱 ──────────────────────────────────────────────
SIDO = {
    "11":"서울","21":"부산","22":"대구","23":"인천","24":"광주",
    "25":"대전","26":"울산","29":"세종","31":"경기","32":"강원",
    "33":"충북","34":"충남","35":"전북","36":"전남","37":"경북",
    "38":"경남","39":"제주","41":"경기","42":"강원","43":"충북",
    "44":"충남","45":"전북","46":"전남","47":"경북","48":"경남","50":"제주",
}
JIMOK = {
    1:"논", 2:"밭", 3:"과수원", 4:"목장", 5:"임야",
    8:"대", 9:"공장용지", 14:"도로", 28:"잡종지",
}
CROP_BY_JIMOK = {
    1: {"name":"벼",    "code":"01"},
    2: {"name":"채소",  "code":"04"},
    3: {"name":"과수",  "code":"02"},
    4: {"name":"목초",  "code":"08"},
}

# 시군코드 → 대표 위경도 (기상청 격자 변환용)
SIGUN_COORD = {
    "11110":(37.5894,126.9783), "11140":(37.5663,126.9997),
    "41110":(37.2636,127.0286), "41130":(37.4138,126.7947),
    "42110":(37.7519,128.8760), "42130":(37.3422,127.9201),
    "43110":(36.6424,127.4890), "43130":(36.9910,127.9256),
    "44100":(36.2291,127.0761), "44130":(36.4626,127.1489),
    "44150":(36.4877,127.5021), "44180":(36.7953,126.6470),
    "44200":(36.3604,127.3500), "44210":(36.0765,126.8888),
    "44230":(36.7897,126.4516), "44250":(36.5211,126.5278),
    "44270":(36.6105,126.6649), "44710":(36.9271,126.6617),
    "44720":(36.7985,126.4534), "44730":(36.8923,126.9073),
    "44740":(36.5879,126.9382), "44750":(36.5176,127.2192),
    "44760":(36.4479,127.1358), "44770":(36.5539,126.7878),
    "44780":(36.3235,127.0128), "44790":(36.1918,127.1025),
    "44800":(36.0954,126.8887), "44810":(36.3547,126.5997),
    "44820":(36.4680,126.3297), "44825":(36.7028,126.3009),
    "45110":(35.8201,127.1489), "45130":(35.9700,127.0214),
    "46110":(34.8160,126.4629), "46130":(34.5965,126.6428),
    "47110":(36.5760,128.5055), "47130":(36.3737,128.1556),
    "48110":(35.1798,128.0809), "48120":(35.5384,128.2113),
    "50110":(33.4890,126.4983),
}

def pnu_to_info(pnu: str) -> dict:
    sido_cd  = pnu[:2]
    sigun_cd = pnu[:5]
    jimok_cd = int(pnu[15:17]) if len(pnu) >= 17 else 1
    coord    = SIGUN_COORD.get(sigun_cd, (36.5, 127.5))
    crop     = CROP_BY_JIMOK.get(jimok_cd, {"name":"일반작물","code":"00"})
    return {
        "sido":     SIDO.get(sido_cd, "미확인"),
        "sigun_cd": sigun_cd,
        "jimok_cd": jimok_cd,
        "jimok":    JIMOK.get(jimok_cd, "기타"),
        "crop":     crop,
        "lat":      coord[0],
        "lng":      coord[1],
    }

# ── 기상청 격자 변환 (Lambert 투영) ───────────────────────
def latlng_to_grid(lat: float, lng: float) -> tuple[int, int]:
    RE, GRID = 6371.00877, 5.0
    SLAT1, SLAT2, OLON, OLAT = 30.0, 60.0, 126.0, 38.0
    XO, YO = 43, 136
    DEGRAD = math.pi / 180
    re = RE / GRID
    slat1, slat2 = SLAT1 * DEGRAD, SLAT2 * DEGRAD
    olon, olat   = OLON * DEGRAD, OLAT * DEGRAD
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / \
         math.log(math.tan(math.pi * .25 + slat2 * .5) / math.tan(math.pi * .25 + slat1 * .5))
    sf = math.pow(math.tan(math.pi * .25 + slat1 * .5), sn) * math.cos(slat1) / sn
    ro = re * sf / math.pow(math.tan(math.pi * .25 + olat * .5), sn)
    ra = re * sf / math.pow(math.tan(math.pi * .25 + lat * DEGRAD * .5), sn)
    theta = lng * DEGRAD - olon
    if theta >  math.pi: theta -= 2 * math.pi
    if theta < -math.pi: theta += 2 * math.pi
    theta *= sn
    nx = math.floor(ra * math.sin(theta) + XO + .5)
    ny = math.floor(ro - ra * math.cos(theta) + YO + .5)
    return int(nx), int(ny)

# 기상청 base_date / base_time 계산
def get_base_datetime() -> tuple[str, str]:
    now = datetime.now()
    h   = now.hour
    # 발표 시각: 02,05,08,11,14,17,20,23
    slots = [2, 5, 8, 11, 14, 17, 20, 23]
    valid = [s for s in slots if h >= s + 1]
    if valid:
        bt   = valid[-1]
        date = now
    else:
        bt   = 23
        date = now - timedelta(days=1)
    return date.strftime("%Y%m%d"), f"{bt:02d}00"

# ── HTTP 헬퍼 ──────────────────────────────────────────────
async def get_json(url: str, params: dict) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(url, params=params)
            r.raise_for_status()
            return r.json()
    except Exception:
        return None

# ── 팜맵 API 호출 ──────────────────────────────────────────
async def call_farmmap(endpoint: str, params: dict, cache_key: str, ttl: int):
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    if not API_KEY:
        return None
    url = f"{FARMMAP_BASE}/{endpoint}"
    data = await get_json(url, {"serviceKey": API_KEY, "type": "json",
                                "pageNo": 1, "numOfRows": 20, **params})
    if data:
        code = data.get("response", {}).get("header", {}).get("resultCode", "00")
        if code in ("00", "0000"):
            cache_set(cache_key, data, ttl)
            return data
    return None

# ── 기상청 API 호출 ────────────────────────────────────────
async def call_kma(nx: int, ny: int, base_date: str, base_time: str):
    cache_key = f"kma:{nx}:{ny}:{base_date}:{base_time}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    if not API_KEY:
        return None
    params = {
        "serviceKey": API_KEY,
        "pageNo": 1, "numOfRows": 1000,
        "dataType": "JSON",
        "base_date": base_date, "base_time": base_time,
        "nx": nx, "ny": ny,
    }
    data = await get_json(f"{KMA_BASE}/getVilageFcst", params)
    if data:
        cache_set(cache_key, data, TTL["weather"])
    return data

# ── 응답 파싱 ──────────────────────────────────────────────
def extract_items(data) -> list:
    if not data or isinstance(data, Exception):
        return []
    try:
        it = data["response"]["body"]["items"]["item"]
        return it if isinstance(it, list) else [it]
    except (KeyError, TypeError):
        return []

def parse_kma(data) -> dict | None:
    """기상청 단기예보 응답 → 오늘 기상 + 주간 예보"""
    items = extract_items(data)
    if not items:
        return None

    by_slot: dict = {}
    for it in items:
        k = it["fcstDate"] + it["fcstTime"]
        if k not in by_slot:
            by_slot[k] = {"date": it["fcstDate"], "time": it["fcstTime"]}
        by_slot[k][it["category"]] = it["fcstValue"]

    slots = sorted(by_slot.values(), key=lambda x: x["date"] + x["time"])
    today_date = slots[0]["date"] if slots else ""
    today = [s for s in slots if s["date"] == today_date]

    def safe_float(val, default=0.0):
        try: return float(val)
        except: return default

    temps   = [safe_float(s.get("TMP", s.get("T1H"))) for s in today if s.get("TMP") or s.get("T1H")]
    humids  = [safe_float(s.get("REH", 65)) for s in today if s.get("REH")]
    rains   = [safe_float(s.get("PCP", "0").replace("강수없음","0").replace("mm","")) for s in today]
    sky_map = {"1":"맑음","3":"구름많음","4":"흐림"}
    sky     = sky_map.get(today[0].get("SKY","1"), "맑음") if today else "맑음"

    avg_temp = round(sum(temps)/len(temps), 1) if temps else 15.0
    max_temp = round(max(temps), 1) if temps else 20.0
    min_temp = round(min(temps), 1) if temps else 10.0
    avg_hm   = round(sum(humids)/len(humids)) if humids else 65
    sum_rn   = round(sum(r for r in rains if r > 0), 1)

    # 주간 예보 (날짜별)
    by_date: dict = {}
    for s in slots:
        d = s["date"]
        if d not in by_date:
            by_date[d] = {"temps":[], "rains":[], "skies":[]}
        t = safe_float(s.get("TMP") or s.get("T1H"))
        if t: by_date[d]["temps"].append(t)
        rn = safe_float(s.get("PCP","0").replace("강수없음","0").replace("mm",""))
        if rn > 0: by_date[d]["rains"].append(rn)
        if s.get("SKY"): by_date[d]["skies"].append(s["SKY"])

    day_labels = ["오늘","내일","모레"]
    weekly = []
    for i, (dk, dd) in enumerate(list(by_date.items())[:6]):
        ts = dd["temps"]
        sk = max(set(dd["skies"]), key=dd["skies"].count) if dd["skies"] else "1"
        weekly.append({
            "day":  day_labels[i] if i < 3 else f"{int(dk[6:8])}일",
            "min":  round(min(ts), 1) if ts else 10.0,
            "max":  round(max(ts), 1) if ts else 20.0,
            "rain": round(sum(dd["rains"]), 1),
            "desc": sky_map.get(sk, "맑음"),
        })

    return {
        "avgTemp": avg_temp, "maxTemp": max_temp, "minTemp": min_temp,
        "sumRn": sum_rn, "avgHm": avg_hm, "sky": sky,
        "weekly": weekly, "source": "kma",
    }

# ── 작물별 기준값 테이블 ──────────────────────────────────
# ph: [절대min, 최적min, 최적max, 절대max]
# temp: [최적min°C, 최적max°C]
# om: 유기물 적정 최솟값(g/kg), avP: 유효인산 적정 최솟값(mg/kg)
CROP_CRITERIA = {
    "rice":        {"ph":[5.0,5.5,7.0,7.5], "temp":[20,30], "om":25, "avP":80},
    "barley":      {"ph":[5.5,6.0,7.0,7.5], "temp":[8,18],  "om":20, "avP":70},
    "cabbage":     {"ph":[6.0,6.5,7.5,8.0], "temp":[12,20], "om":30, "avP":100},
    "radish":      {"ph":[5.5,6.0,7.0,7.5], "temp":[15,22], "om":25, "avP":90},
    "pepper":      {"ph":[5.5,6.0,7.0,7.5], "temp":[22,28], "om":25, "avP":100},
    "garlic":      {"ph":[5.5,6.0,7.0,7.5], "temp":[15,22], "om":20, "avP":80},
    "onion":       {"ph":[5.5,6.0,7.0,7.5], "temp":[15,25], "om":20, "avP":80},
    "potato":      {"ph":[5.0,5.5,6.5,7.0], "temp":[15,22], "om":25, "avP":90},
    "sweetpotato": {"ph":[5.0,5.5,6.5,7.0], "temp":[22,30], "om":15, "avP":70},
    "apple":       {"ph":[6.0,6.5,7.0,7.5], "temp":[15,25], "om":30, "avP":100},
    "pear":        {"ph":[5.5,6.0,7.0,7.5], "temp":[15,25], "om":25, "avP":90},
    "grape":       {"ph":[6.0,6.5,7.0,7.5], "temp":[20,28], "om":25, "avP":90},
    "strawberry":  {"ph":[5.5,6.0,6.5,7.0], "temp":[18,25], "om":25, "avP":80},
    "watermelon":  {"ph":[5.5,6.0,7.0,7.5], "temp":[22,30], "om":20, "avP":80},
    "soybean":     {"ph":[6.0,6.5,7.0,7.5], "temp":[20,28], "om":20, "avP":70},
    # 지목 코드 기반 자동 매핑용 (crop_code 앞자리)
    "01": "rice", "02": "apple", "04": "cabbage", "08": "strawberry", "09": "soybean",
}

# 작물 기준값 조회 (crop_key 또는 crop_code로)
def get_crop_criteria(crop_key: str) -> dict:
    # crop_code(예: "01") → crop_key(예: "rice") 변환
    if crop_key in CROP_CRITERIA and isinstance(CROP_CRITERIA[crop_key], str):
        crop_key = CROP_CRITERIA[crop_key]
    return CROP_CRITERIA.get(crop_key, CROP_CRITERIA["rice"])

# ── 건강 점수 계산 (작물별 기준값 적용) ───────────────────
def calc_score(soil: dict | None, weather: dict | None, pests: list,
               crop_key: str = "rice") -> dict:
    cr = get_crop_criteria(crop_key)
    ph_min, ph_opt_min, ph_opt_max, ph_max = cr["ph"]
    t_opt_min, t_opt_max = cr["temp"]

    # ── 토양 점수 (40점): 작물별 최적 pH 범위 기준 ──
    if soil:
        ph   = float(soil.get("ph") or soil.get("soilPh") or 6.5)
        om   = float(soil.get("om") or soil.get("soilOm") or 25)
        av_p = float(soil.get("avP") or soil.get("soilAvailPhosphate") or 100)

        # pH 점수
        if ph_opt_min <= ph <= ph_opt_max:
            ph_score = 40
        elif ph_min <= ph < ph_opt_min:
            ph_score = round(40 - (ph_opt_min - ph) / (ph_opt_min - ph_min) * 20)
        elif ph_opt_max < ph <= ph_max:
            ph_score = round(40 - (ph - ph_opt_max) / (ph_max - ph_opt_max) * 20)
        else:
            ph_score = 8  # 적정 범위 완전 벗어남

        # 유기물·인산 보정
        om_bonus  = 3 if om >= cr["om"] else (0 if om >= cr["om"] * 0.7 else -4)
        avp_bonus = 2 if av_p >= cr["avP"] else (0 if av_p >= cr["avP"] * 0.7 else -3)
        soil_score = max(0, min(40, round(ph_score + om_bonus + avp_bonus)))
        soil_out   = {
            "ph": ph, "om": om, "avP": av_p, "source": "api",
            "phOptMin": ph_opt_min, "phOptMax": ph_opt_max,
        }
    else:
        soil_score = 26
        soil_out   = {
            "source": "fallback", "note": "토양검정 이력 없음 — 지역 평균 적용",
            "phOptMin": ph_opt_min, "phOptMax": ph_opt_max,
        }

    # ── 기상 점수 (30점): 작물별 생육 최적 온도 기준 ──
    if weather:
        t = float(weather.get("avgTemp", 17))
        if t_opt_min <= t <= t_opt_max:
            t_score = 30
        elif t_opt_min - 8 <= t < t_opt_min:
            t_score = round(30 - (t_opt_min - t) / 8 * 16)
        elif t_opt_max < t <= t_opt_max + 8:
            t_score = round(30 - (t - t_opt_max) / 8 * 16)
        else:
            t_score = 8

        t_score -= 8 if weather.get("sumRn", 0) > 150 else (4 if weather.get("sumRn", 0) > 80 else 0)
        t_score -= 4 if weather.get("avgHm", 0) > 85 else 0
        weather_score = max(0, min(30, round(t_score)))
        weather_out   = {
            **weather,
            "source":   weather.get("source", "api"),
            "tOptMin":  t_opt_min,
            "tOptMax":  t_opt_max,
        }
    else:
        weather_score = 20
        weather_out   = {
            "source": "fallback",
            "tOptMin": t_opt_min, "tOptMax": t_opt_max,
        }

    # ── 병해충 점수 (30점) ──
    high = sum(1 for p in pests if p.get("risk") == "high")
    mid  = sum(1 for p in pests if p.get("risk") == "mid")
    pest_score = max(0, 30 - high * 8 - mid * 4)

    total = soil_score + weather_score + pest_score
    return {
        "total":         total,
        "grade":         "좋음" if total >= 70 else "보통" if total >= 40 else "나쁨",
        "soil_score":    soil_score,
        "weather_score": weather_score,
        "pest_score":    pest_score,
        "soil":          soil_out,
        "weather":       weather_out,
        "crop_key":      crop_key,
        "criteria":      {"ph": cr["ph"], "temp": cr["temp"], "om": cr["om"], "avP": cr["avP"]},
    }

# ════════════════════════════════════════════════════════
#  FastAPI 앱
# ════════════════════════════════════════════════════════
app = FastAPI(
    title="팜스코프 API v2",
    description="팜맵 + 기상청 통합 농지 건강 대시보드 백엔드",
    version="2.0.0",
    docs_url="/docs" if DEBUG else None,
    redoc_url=None,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET"],
    allow_headers=["*"],
)

@app.on_event("startup")
async def startup():
    fm = ("✅ " + API_KEY[:6]+"****"+API_KEY[-4:]) if API_KEY else "❌ 미설정"
    km = ("✅ " + API_KEY[:6]+"****"+API_KEY[-4:]) if API_KEY else "❌ 미설정"
    print(f"팜맵 API 키: {fm}")
    print(f"기상청 API 키: {km}")

# ── 상태 확인 ──────────────────────────────────────────────
@app.get("/")
async def root():
    return {"service":"팜스코프 API","version":"2.0.0","status":"running"}

@app.get("/health")
async def health():
    return {"status":"ok","farmmap_key":bool(API_KEY),"kma_key":bool(API_KEY),"cache_size":len(_cache)}

# ── 핵심: PNU 기반 종합 건강 점수 ─────────────────────────
@app.get("/api/farmland/{pnu}/health")
async def get_health(
    pnu: str,
    crop_code: Optional[str] = Query(None),   # 팜맵 병해충용 코드 (01, 02 등)
    crop_key:  Optional[str] = Query(None),   # 작물 키 (rice, apple 등) — 점수 기준
):
    if not pnu.isdigit() or len(pnu) != 19:
        raise HTTPException(400, "PNU는 19자리 숫자입니다.")

    info = pnu_to_info(pnu)

    # 작물 정보 결정
    # crop_key 우선, auto/없으면 지목 기반 자동
    JIMOK_AUTO_MAP = {1:"rice", 2:"cabbage", 3:"apple", 4:"strawberry", 5:"soybean"}
    jimok_cd  = int(pnu[15:17]) if len(pnu) >= 17 else 1
    auto_key  = JIMOK_AUTO_MAP.get(jimok_cd, "rice")

    if not crop_key or crop_key == "auto":
        resolved_crop_key = auto_key
    elif crop_key in CROP_CRITERIA and isinstance(CROP_CRITERIA[crop_key], dict):
        resolved_crop_key = crop_key
    else:
        resolved_crop_key = auto_key

    # 병해충 API용 crop_code 결정
    cr = get_crop_criteria(resolved_crop_key)
    api_crop_code = crop_code or info["crop"]["code"]

    nx, ny = latlng_to_grid(info["lat"], info["lng"])
    bd, bt = get_base_datetime()

    # 팜맵(토양·병해충) + 기상청 병렬 호출
    soil_raw, pest_raw, kma_raw = await asyncio.gather(
        call_farmmap(
            "getFarmmapSoilAnalysisService/getPnuBasedSoilAnalsInfo",
            {"pnu": pnu}, f"soil:{pnu}", TTL["soil"],
        ),
        call_farmmap(
            "getFarmmapPestService/getAreaBasedPestInfo",
            {"pnu": pnu, "cropCode": api_crop_code},
            f"pest:{pnu}:{api_crop_code}", TTL["pest"],
        ),
        call_kma(nx, ny, bd, bt),
        return_exceptions=True,
    )

    soil_items = extract_items(soil_raw)
    soil       = soil_items[0] if soil_items else None
    weather    = parse_kma(kma_raw)

    pest_items = extract_items(pest_raw)
    pests = []
    for p in pest_items:
        rl = int(p.get("riskLevel") or p.get("pestRisk") or 2)
        pests.append({**p, "risk": "high" if rl>=3 else "mid" if rl==2 else "low"})

    # 팜맵 병해충 없으면 NCPMS fallback
    pest_source = "farmmap" if pests else "ncpms"
    if not pests:
        pests = await call_ncpms(resolved_crop_key)

    # 작물별 기준값으로 점수 계산
    score = calc_score(soil, weather, pests, crop_key=resolved_crop_key)

    return {
        "success": True,
        "pnu":     pnu,
        "info":    {
            "sido":     info["sido"],
            "jimok":    info["jimok"],
            "crop":     info["crop"]["name"],
            "crop_key": resolved_crop_key,
            "lat":      info["lat"],
            "lng":      info["lng"],
            "grid":     {"nx": nx, "ny": ny},
        },
        "score":   score,
        "pest":    pests[:5],
        "sources": {
            "soil":    "api"     if soil       else "fallback",
            "weather": "kma"     if weather    else "fallback",
            "pest":    pest_source,
        },
    }

# ── 토양만 조회 ────────────────────────────────────────────
@app.get("/api/soil")
async def get_soil(pnu: str = Query(...)):
    data = await call_farmmap(
        "getFarmmapSoilAnalysisService/getPnuBasedSoilAnalsInfo",
        {"pnu": pnu}, f"soil:{pnu}", TTL["soil"],
    )
    items = extract_items(data)
    return {"success": True, "count": len(items), "items": items}

# ── 기상만 조회 ────────────────────────────────────────────
@app.get("/api/weather")
async def get_weather(pnu: str = Query(...)):
    info   = pnu_to_info(pnu)
    nx, ny = latlng_to_grid(info["lat"], info["lng"])
    bd, bt = get_base_datetime()
    data   = await call_kma(nx, ny, bd, bt)
    result = parse_kma(data)
    return {"success": True, "weather": result, "grid": {"nx":nx,"ny":ny}}

# ── NCPMS 작물 병해충 정보 호출 ──────────────────────────────
async def call_ncpms(crop_key: str) -> list:
    """팜맵 병해충 데이터 없을 때 fallback — 작물별 병해충 정보 백과사전"""
    ncpms_code = NCPMS_CROP_CODE.get(crop_key)
    if not ncpms_code or not API_KEY:
        return []

    cache_key = f"ncpms:{crop_key}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    try:
        params = {
            "serviceKey": API_KEY,
            "serviceCode": "SVC03",       # 병해충 검색 서비스
            "cropCode": ncpms_code,
            "numOfRows": 10,
            "pageNo": 1,
            "dataType": "json",
        }
        async with httpx.AsyncClient(timeout=8.0) as c:
            r = await c.get(f"{NCPMS_BASE}/getCropsInfo", params=params)
            if not r.ok:
                return []
            data = r.json()

        items = []
        raw = data.get("response", {}).get("body", {}).get("items", {})
        item_list = raw.get("item", []) if isinstance(raw, dict) else []
        if isinstance(item_list, dict):
            item_list = [item_list]

        for it in item_list[:5]:
            items.append({
                "name":      it.get("insectKorName") or it.get("pestName") or "병해충",
                "cropNm":    it.get("cropName", ""),
                "risk":      "mid",   # NCPMS는 위험도 없음 → 기본 경계
                "action":    it.get("preventMethod") or it.get("symptom") or "전문가 상담 권장",
                "source":    "ncpms",
                "desc":      it.get("symptom", ""),
            })

        cache_set(cache_key, items, 86400)  # 1일 캐시
        return items
    except Exception:
        return []

# ── 병해충만 조회 ──────────────────────────────────────────
@app.get("/api/pest")
async def get_pest(pnu: str = Query(...), crop_code: Optional[str] = Query(None), crop_key: Optional[str] = Query(None)):
    info = pnu_to_info(pnu)
    code = crop_code or info["crop"]["code"]
    resolved_key = crop_key if crop_key and crop_key != "auto" else info["crop"].get("key","rice")

    # 팜맵 병해충 시도
    data = await call_farmmap(
        "getFarmmapPestService/getAreaBasedPestInfo",
        {"pnu": pnu, "cropCode": code},
        f"pest:{pnu}:{code}", TTL["pest"],
    )
    items = extract_items(data)
    for p in items:
        rl = int(p.get("riskLevel") or 2)
        p["risk"] = "high" if rl>=3 else "mid" if rl==2 else "low"

    # 팜맵 데이터 없으면 NCPMS fallback
    source = "farmmap"
    if not items:
        items = await call_ncpms(resolved_key)
        source = "ncpms"

    return {"success": True, "count": len(items), "items": items, "source": source}

# ── 캐시 초기화 ────────────────────────────────────────────
@app.delete("/admin/cache")
async def clear_cache(secret: str = Query(...)):
    if secret != os.getenv("ADMIN_SECRET",""):
        raise HTTPException(403, "권한 없음")
    n = len(_cache); _cache.clear()
    return {"cleared": n}
