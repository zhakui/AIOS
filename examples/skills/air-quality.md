---
name: air.quality
version: 1.0.0
description: 查询城市空气质量
applies_to: agent
---

## purpose

遇到空气质量提问时，先拿到城市坐标，再取该坐标的 PM2.5 与 AQI。这一步由
`air.quality` Workflow 完成——它已经串好了「地名解析 → 空气质量查询」两次请求，
不要自己拼查询串。

## criteria

- 拿不到数值就明说拿不到，不猜、不用训练数据里的历史值冒充实时值。
- 单位和指数名以返回数据为准：PM2.5 通常是 µg/m³，AQI 有欧洲与美国两套，都要说明是哪一套。
- 数值对身体的影响按数据说，不给医疗建议。

## procedure

1. 调 `air.quality` Workflow，传 `{"city": "<城市名>"}`。
2. 返回 `pm2_5` / `european_aqi` / `us_aqi` 与 `units`，按其原文汇报。
3. 若城市无法解析或服务未配置，直接说明缺什么，不要退化成估算。

## output

用一句话给出 PM2.5 与 AQI，并注明用的是哪套指数；必要时补一句对敏感人群的含义。
