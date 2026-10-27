# AIOS 静态文档站

本目录由生成器产出，不要手工编辑 HTML：

```sh
python -m tools.build_docs_site
```

入口：`index.html`（目录）、`deployment.html`（部署详细说明书）、`sdk/index.html`
（SDK 接口总览与全部方法索引）。每个方法页含权限、副作用、参数表和 Python / Java / Rust
示例。生成器从 `aios.infra.catalog.METHOD_INDEX` 读取接口清单；缺少描述或示例时会拒绝构建。
