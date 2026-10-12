"""Trip workflow demo: locate -> live weather -> surrounding travel plan.

A single declarative DAG (aios/services/platform.py step_workflow) with four nodes:

1. locate  : builtin.network.request -> ipwho.is (IP -> city / lat / lon)
             or, when --city/--lat/--lon is given, a geocoding lookup (city -> lat / lon)
2. weather : builtin.network.request -> open-meteo (lat / lon -> current + daily forecast)
             the request path is BUILT from step 1 via {"$ref": "steps.locate.json.latitude"}
3. facts   : value node              -> assembles the prompt facts deterministically
4. plan    : model node              -> writes the surrounding travel plan

Nothing but the last node involves the model, so the location and weather facts are
deterministic and auditable; the model only turns them into advice.

IP geolocation reflects the egress IP of the machine running the Core (VPN/proxy/cloud
egress included) and public IP databases disagree, so pass --city for a specific place.

Prerequisites (administrator, once per Core):

  python -m aios --home .aios call admin.network.configure --params-file examples/trip_demo/network-service-ipgeo.json
  python -m aios --home .aios call admin.network.configure --params-file examples/trip_demo/network-service-weather.json
  # only needed for --city:
  python -m aios --home .aios call admin.network.configure --params-file examples/trip_demo/network-service-geocode.json

Then:

  python -m aios install examples/trip_demo/manifest.json --grant-requested --credential-out .aios/trip-demo.token
  python -m examples.trip_demo.main --token-file .aios/trip-demo.token
  python -m examples.trip_demo.main --token-file .aios/trip-demo.token --city 成都
"""
import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
try:  # allow `python examples/<name>/main.py` from any working directory
    import aios  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - convenience path
    sys.path.insert(0, str(_ROOT))
from aios.infra.errors import AiosError
from aios.sdk.client import Client

for _stream in (sys.stdout, sys.stderr):  # model output may contain emoji / CJK
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

IPGEO_FIELDS = "?fields=city,region,country,latitude,longitude"
WEATHER_CURRENT = "&current=temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m"
WEATHER_DAILY = ("&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                 "precipitation_probability_max")
CITY_REF = {"$ref": "steps.locate.json.results.0"}

WEATHER_TEXT = {
    0: "晴", 1: "大部晴朗", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 61: "小雨", 63: "中雨", 65: "大雨",
    71: "小雪", 73: "中雪", 75: "大雪", 80: "阵雨", 81: "强阵雨", 82: "暴雨",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷暴冰雹",
}


def weather_text(code):
    return WEATHER_TEXT.get(code, f"天气代码 {code}")


def locate_node(mode, city=None):
    """Step 1 differs per mode but always yields {city, region, country, latitude, longitude}."""
    if mode == "coordinates":
        # Explicit coordinates: no network call, the value node returns them verbatim.
        return {"id": "locate", "kind": "value",
                "params": {"value": {"city": {"$ref": "input.city"},
                                     "region": {"$ref": "input.region"},
                                     "country": {"$ref": "input.country"},
                                     "latitude": {"$ref": "input.latitude"},
                                     "longitude": {"$ref": "input.longitude"}}}}
    if mode == "city":
        return {"id": "locate", "kind": "tool",
                "params": {"tool_id": "builtin.network.request", "arguments": {
                    "service": "geocode",
                    "path": {"$concat": ["?name=", {"$ref": "input.city"},
                                         "&count=1&language=zh&format=json"]}}}}
    return {"id": "locate", "kind": "tool",
            "params": {"tool_id": "builtin.network.request",
                       "arguments": {"service": "ipgeo", "path": IPGEO_FIELDS}}}


def locate_refs(mode):
    """Field references into the locate result, which differ per mode.

    ip           -> tool result is {status, body, json:{...}}      -> steps.locate.json.<field>
    city         -> geocoding returns {results:[{...}]}            -> steps.locate.json.results.0.<field>
    coordinates  -> value node returns the object directly          -> steps.locate.<field>
    """
    if mode == "coordinates":
        return {field: {"$ref": f"steps.locate.{field}"}
                for field in ("city", "region", "country", "latitude", "longitude")}
    if mode == "city":
        return {"city": {"$ref": "steps.locate.json.results.0.name"},
                "region": {"$ref": "steps.locate.json.results.0.admin1"},
                "country": {"$ref": "steps.locate.json.results.0.country"},
                "latitude": {"$ref": "steps.locate.json.results.0.latitude"},
                "longitude": {"$ref": "steps.locate.json.results.0.longitude"}}
    return {field: {"$ref": f"steps.locate.json.{field}"}
            for field in ("city", "region", "country", "latitude", "longitude")}


def build_definition(days=1, mode="ip", max_tokens=1024, model_profile=None, model_timeout_ms=180000):
    """Four-node DAG: locate -> weather -> facts -> plan."""
    refs = locate_refs(mode)
    city, region, country = refs["city"], refs["region"], refs["country"]
    latitude, longitude = refs["latitude"], refs["longitude"]
    plan_params = {"max_tokens": max_tokens, "timeout_ms": model_timeout_ms,
                   "prompt": {"$concat": [
                       "你是自驾旅行规划助手。基于以下实测数据，给出周边一日游建议"
                       "不要编造未给出的景点事实，天气与降水以数据为准。\n\n",
                       {"$json": {"$ref": "steps.facts"}},
                       "\n\n出行偏好：", {"$json": {"$ref": "input.style"}}]}}
    if model_profile:
        plan_params["model_profile"] = model_profile
    return {
        "nodes": [
            locate_node(mode),
            {"id": "weather", "kind": "tool", "depends_on": ["locate"],
             "params": {"tool_id": "builtin.network.request", "arguments": {
                 "service": "weather",
                 "path": {"$concat": [
                     "?latitude=", {"$json": latitude},
                     "&longitude=", {"$json": longitude},
                     WEATHER_CURRENT, WEATHER_DAILY,
                     "&forecast_days=", {"$json": {"$ref": "input.days"}},
                     "&timezone=auto"]}}}},
            {"id": "facts", "kind": "value", "depends_on": ["weather"],
             "params": {"value": {"$concat": [
                 "当前位置：", city,
                 "（", region,
                 "，", country,
                 "，纬度 ", {"$json": latitude},
                 "，经度 ", {"$json": longitude},
                 "）\n",
                 "当前天气：温度 ", {"$json": {"$ref": "steps.weather.json.current.temperature_2m"}},
                 "°C，体感 ", {"$json": {"$ref": "steps.weather.json.current.apparent_temperature"}},
                 "°C，湿度 ", {"$json": {"$ref": "steps.weather.json.current.relative_humidity_2m"}},
                 "%，降水 ", {"$json": {"$ref": "steps.weather.json.current.precipitation"}},
                 " mm，风速 ", {"$json": {"$ref": "steps.weather.json.current.wind_speed_10m"}},
                 " km/h，天气代码 ", {"$json": {"$ref": "steps.weather.json.current.weather_code"}}, "\n",
                 "今日预报：最高 ", {"$json": {"$ref": "steps.weather.json.daily.temperature_2m_max.0"}},
                 "°C / 最低 ", {"$json": {"$ref": "steps.weather.json.daily.temperature_2m_min.0"}},
                 "°C，降水概率 ", {"$json": {"$ref": "steps.weather.json.daily.precipitation_probability_max.0"}},
                 "%，降水总量 ",
                 {"$json": {"$ref": "steps.weather.json.daily.precipitation_sum.0"}}, " mm"]}}},
            {"id": "plan", "kind": "model", "depends_on": ["facts"], "params": plan_params},
        ],
        "output": {
            "location": {"city": city,
                         "region": region,
                         "country": country,
                         "latitude": latitude,
                         "longitude": longitude},
            "weather": {"temperature_c": {"$ref": "steps.weather.json.current.temperature_2m"},
                        "apparent_c": {"$ref": "steps.weather.json.current.apparent_temperature"},
                        "humidity_pct": {"$ref": "steps.weather.json.current.relative_humidity_2m"},
                        "precipitation_mm": {"$ref": "steps.weather.json.current.precipitation"},
                        "wind_kmh": {"$ref": "steps.weather.json.current.wind_speed_10m"},
                        "code": {"$ref": "steps.weather.json.current.weather_code"},
                        "high_c": {"$ref": "steps.weather.json.daily.temperature_2m_max.0"},
                        "low_c": {"$ref": "steps.weather.json.daily.temperature_2m_min.0"},
                        "rain_probability_pct": {"$ref": "steps.weather.json.daily.precipitation_probability_max.0"}},
            "facts": {"$ref": "steps.facts"},
            "plan": {"$ref": "steps.plan.text"},
            "plan_model": {"$ref": "steps.plan.model"},
        },
    }


SETUP = {
    "ipgeo": {"base_url": "https://ipwho.is"},
    "weather": {"base_url": "https://api.open-meteo.com/v1/forecast"},
    "geocode": {"base_url": "https://geocoding-api.open-meteo.com/v1/search"},
}
SOURCE_LABEL = {"ip": "IP 定位（出口 IP，受 IP 库精度限制）",
                "city": "城市参数 + 正向地理编码",
                "coordinates": "显式坐标参数"}
def hint_for(error, tokens, timeout_ms):
    """Tailor the advice to what actually happened."""
    detail = error.message or ""
    lines = [f"   工作流失败节点/原因：{error.code} {detail[:400]}"]
    if "reasoning_tokens" in detail:
        lines.append(f"   -> 该模型把全部 {tokens} token 预算都花在 reasoning 上，没有输出正文。")
        lines.append("      单纯加预算通常无效（4096 同样如此）；请改用不产出 reasoning 的模型：")
        lines.append("        --model-profile <name>，或在 .aios/models.json 中把 generation 分类的")
        lines.append("        默认模型换成 gpt-4o-mini / qwen-plus 一类。")
    elif error.code in ("DEADLINE_EXCEEDED", "BACKEND_ERROR"):
        lines.append(f"   -> 模型过慢或中继抖动（本次单次调用上限 {timeout_ms} ms）。")
        lines.append("      可提高 --model-timeout-ms 300000 与 --run-timeout-ms 600000 后重试。")
    lines.append("   定位与天气节点不依赖模型，已在事实卡中给出；只有 plan 这一步受影响。")
    return "\n".join(lines)


def preflight(client, required=("ipgeo", "weather")):
    """Fail fast with the exact fix: admin-side config vs manifest-side declaration.

    `network.status` reports the intersection of what this installation declares and
    what the administrator configured, so a service can be missing for two very
    different reasons - and only one of them is fixed with admin.network.configure.
    """
    status = client.call("network.status", {})
    visible = set(status.get("services", []))
    manifest = client.call("app.self")["manifest"]
    declared = set(manifest.get("resources", {}).get("network", {}).get("services", []))
    need_config = [name for name in required if name in declared and name not in visible]
    need_declaration = [name for name in required if name not in declared]
    if not need_config and not need_declaration:
        return

    if need_declaration:
        print("清单未声明以下网络服务（应用安装时是清单快照，改 manifest 不会影响已安装应用）："
              + ", ".join(need_declaration))
        print(f"   当前已声明：{sorted(declared) or '（无）'}")
        print("   需要重装应用：")
        print("     python -m aios --home .aios call admin.apps.uninstall "
              "{\"app_id\": \"%s\"}" % manifest["app"]["id"])
        print("     python -m aios install examples/trip_demo/manifest.json --grant-requested "
              "--credential-out .aios/trip-demo.token")
    if need_config:
        print("管理员尚未配置以下网络服务：" + ", ".join(need_config))
        print("   请用管理员凭证执行（--params-file 可避免 shell 引号问题）：")
        for name in need_config:
            print("   python -m aios --home .aios call admin.network.configure "
                  + json.dumps({"service": name, "config": SETUP[name]}, ensure_ascii=False))
    raise SystemExit(2)


def resolve_mode(args):
    if args.lat is not None or args.lon is not None:
        require_coords(args)
        return "coordinates", {"city": args.city or "指定位置", "region": args.region or "",
                              "country": args.country or "", "latitude": args.lat, "longitude": args.lon}
    if args.city:
        return "city", {"city": args.city}
    return "ip", {}


def require_coords(args):
    if args.lat is None or args.lon is None:
        raise SystemExit("--lat 与 --lon 必须同时提供")


def run_trip(client, days=1, style="自驾、偏好自然与人文景观", explain=True, mode="ip",
             locate_input=None, max_tokens=1024, model_profile=None, run_timeout_ms=420000,
             model_timeout_ms=180000):
    preflight(client, ("weather", "geocode") if mode == "city" else ("ipgeo", "weather"))
    definition = build_definition(days, mode=mode, max_tokens=max_tokens,
                                 model_profile=model_profile, model_timeout_ms=model_timeout_ms)
    payload = {"days": days, "style": style, "budget": {"timeout_ms": run_timeout_ms}, **(locate_input or {})}
    run = client.workflows.run(definition=definition, input=payload)
    if explain:
        for event in _drain(run, timeout=20):
            if event["type"] in ("workflow.node_completed", "tool.started", "tool.finished", "run.failed"):
                print("  [event]", event["type"], json.dumps(event["data"], ensure_ascii=False)[:160])
    return run.result(timeout=240)


def _drain(run, timeout):
    try:
        for event in run.events(timeout=timeout):
            yield event
    except TimeoutError:
        return


def main():
    parser = argparse.ArgumentParser(description="locate -> weather -> trip plan workflow")
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--days", type=int, default=1, help="forecast_days for the weather lookup")
    parser.add_argument("--style", default="自驾、偏好自然与人文景观")
    parser.add_argument("--city", help="改为按城市名正向地理编码定位（推荐，IP 定位受出口 IP 影响）")
    parser.add_argument("--lat", type=float, help="显式纬度（需与 --lon 同时提供）")
    parser.add_argument("--lon", type=float, help="显式经度（需与 --lat 同时提供）")
    parser.add_argument("--region", default="", help="配合 --lat/--lon 使用的行政区名")
    parser.add_argument("--country", default="", help="配合 --lat/--lon 使用的国家名")
    parser.add_argument("--max-tokens", type=int, default=1024,
                        help="plan 节点 token 预算；推理模型会把预算花在 reasoning 上")
    parser.add_argument("--model-timeout-ms", type=int, default=180000,
                        help="plan 节点的单次模型调用超时（不得超过 run 截止期）")
    parser.add_argument("--run-timeout-ms", type=int, default=420000,
                        help="整个 run 的截止期；受清单 resources.ai.timeout_ms 上限约束")
    parser.add_argument("--model-profile", help="为 plan 节点指定模型 profile（按分类配置里的名字）")
    parser.add_argument("--json", action="store_true", help="print the raw workflow output only")
    args = parser.parse_args()

    client = Client(args.endpoint, args.token_file.read_text(encoding="utf-8").strip(), timeout=120)
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})

    mode, locate_input = resolve_mode(args)
    try:
        result = run_trip(client, args.days, args.style, explain=not args.json, mode=mode,
                          locate_input=locate_input, max_tokens=args.max_tokens,
                          model_profile=args.model_profile, run_timeout_ms=args.run_timeout_ms,
                          model_timeout_ms=args.model_timeout_ms)
    except AiosError as error:
        if "network service" in (error.message or ""):
            print(f"工作流失败：{error.message}")
            print("请用管理员凭证执行（--params-file 可避免 shell 引号问题）：")
            for name, config in SETUP.items():
                print("  python -m aios --home .aios call admin.network.configure "
                      + json.dumps({"service": name, "config": config}, ensure_ascii=False))
            return 2
        print(hint_for(error, args.max_tokens, args.model_timeout_ms))
        return 3

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    location, weather = result["location"], result["weather"]
    print(f"\n== 1) 定位（{SOURCE_LABEL[mode]}） ==")
    print(f"   {location['city']} / {location['region']} / {location['country']}  "
          f"({location['latitude']}, {location['longitude']})")
    print("\n== 2) 实时天气 ==")
    print(f"   {weather['temperature_c']}°C（体感 {weather['apparent_c']}°C，{weather_text(weather['code'])}）"
          f"  湿度 {weather['humidity_pct']}%  降水 {weather['precipitation_mm']}mm  风 {weather['wind_kmh']}km/h")
    print(f"   今日 {weather['low_c']}~{weather['high_c']}°C  降水概率 {weather['rain_probability_pct']}%")
    print("\n== 事实卡（确定性拼接，无模型参与） ==")
    for line in result["facts"].splitlines():
        print("   " + line)
    print(f"\n== 3) 周边旅游计划（模型生成，model={result.get('plan_model')}） ==")
    plan = (result.get("plan") or "").strip()
    if plan:
        print(plan)
    else:
        print("（模型返回空内容）")
        print("   -> 该模型把全部 token 预算花在 reasoning 上，未输出正文；"
              "请改用非推理模型（--model-profile 或调整 .aios/models.json 的 generation 默认模型）。")
        print("   定位与天气节点不依赖模型，已在事实卡中给出。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
