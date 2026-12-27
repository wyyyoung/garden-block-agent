# 花园街区，梦中情居 · Garden Block Agent

面向政府、规划管理及城市更新部门的街区降温 Agent 应用。通过地图查询、专业知识图谱和情景模拟，辅助街区更新前期研判、候选措施比较与方案沟通。

## 项目能力

- **街道选择**：搜索、地图点击、边界高亮与自动定位，覆盖现有数据支持的北京街道。
- **土地利用**：读取本地分类栅格，展示地类分布、环形图、面积柱状图及分类高亮。
- **天气查询**：点击地图查询所在区县的实况天气和四天预报，展示实际发布时间。
- **知识图谱**：支持三维旋转、关系交互、处方关联高亮和证据原文查看。支持上传 PDF、DOCX、DOC、TXT、Markdown、JSON 补充知识。
- **降温处方**：综合用地画像、周边设施和知识证据生成措施及改造面积，再执行地类与共享面积预算校验。
- **情景模拟**：展示土地转移矩阵、改造前后地类与温度对照，并将地类发生变化的像元叠加到地图。

## 高德与 Agent 实现

前端使用高德 JS API 2.0 的地图、多边形覆盖物和图像图层。后端调用逆地理编码、周边搜索和天气 Web API，并通过 Streamable HTTP 接入 MCP Server，使用 `maps_around_search` 获取学校、公园及社区设施。

应用按任务流程组织工具调用，将空间查询结果、本地地类统计与知识图谱交给大语言模型，再由本地计算模块校验面积并模拟。当前工具选择由后端流程控制。

技术栈为 Vue 3、TypeScript、Vite、Django、GDAL、NumPy、Three.js 和 3d-force-graph。默认模型配置为 `qwen3.8-flash`，通过兼容 OpenAI Chat Completions 的 API 接入。

## 数据准备

仓库包含街道边界和初始知识图谱。栅格、运行环境、缓存、日志及用户上传的文档未纳入仓库。

请向项目维护者获取配套栅格包，按 `data/raster-manifest.json` 的路径放置文件。清单提供文件大小和 SHA-256 校验值，主要包括：

| 路径 | 用途 |
| --- | --- |
| `data/North_Beijing.tif` | 原始土地利用 |
| `data/shadow_rasters_beijing/Shadow_*.tif` | 分时阴影 |
| `data/Beijing_MOD11A1_LST_20260720.tif` | 模拟使用的历史地表温度 |
| `data/utci_all.tif` | 热舒适分析 |
| `data/Beijing_Heat_Risk_2025_1km_RiskIndex.tif` | 热风险 |
| `data/pop_100m_beijing.tif` | 人口分布 |
| `data/Beijing_2025_1km_*_Exposure.tif` | 特殊人群暴露度 |

天气页面使用在线天气接口。模拟使用本地数据，结果属于情景比较，尚未完成现场校准。天气为区县级数据，街道内多个点可能返回相同结果。

## 配置

将仓库根目录的 `.env.example` 复制为 `.env`，填写：

| 变量 | 说明 |
| --- | --- |
| `AMAP_WEBSERVICE_KEY` | Web 服务 Key |
| `AMAP_MCP_KEY` | MCP Key |
| `AMAP_JSAPI_KEY` | JS API Key |
| `AMAP_JSAPI_SECURITY_KEY` | JS API 安全密钥 |
| `LLM_API_KEY` | 自行填写的模型服务密钥 |
| `LLM_BASE_URL` | 模型 API 基础地址，不含 chat/completions |
| `LLM_MODEL` | 模型名称 |
| `DJANGO_SECRET_KEY` | 部署环境自行生成的随机字符串 |

作者授权在示例配置中提供高德配置。LLM 密钥未提交，`.env` 被 Git 忽略。部署时应将高德平台域名和 IP 白名单与实际环境匹配。JS API 安全密钥通过后端代理附加。

文字型 PDF 直接提取文本，扫描 PDF 需要自行配置 `SILICONFLOW_API_KEY`、`SILICONFLOW_BASE_URL` 和 `SILICONFLOW_OCR_MODEL`。旧 DOC 依赖 Windows Microsoft Word，其他服务器建议上传 DOCX。

## Windows 本地启动

需要 Node.js 20 或更高版本，以及可创建 Python 3.11 / GDAL 环境的 Conda。先完成数据准备和配置，再在项目根目录执行：

```powershell
Copy-Item .env.example .env
# 编辑 .env 填写 LLM_API_KEY
$env:CONDA_BASE_PYTHON = 'D:\Anaconda\python.exe'
.\setup.ps1
.\start.ps1
```

浏览器打开 [http://127.0.0.1:5185](http://127.0.0.1:5185)。安装脚本创建项目专用环境，启动脚本启动前端、后端和知识处理队列。停止服务运行：

```powershell
.\stop.ps1
```

本机默认后端端口为 8185。首次生成街道画像可能需要读取原始栅格。

## 服务器部署

以下以 Linux、Conda 和 Nginx 为例。先克隆仓库，准备配套数据，并复制、填写 `.env`。

```bash
conda create -p ./backend/.conda-env -c conda-forge python=3.11 gdal pip -y
conda run -p ./backend/.conda-env python -m pip install -r backend/requirements.txt
cd frontend
npm ci
npm run build
cd ..
```

部署环境额外设置：

```dotenv
DJANGO_DEBUG=0
DJANGO_ALLOWED_HOSTS=garden.example.com,127.0.0.1,localhost
DJANGO_CSRF_TRUSTED_ORIGINS=https://garden.example.com
```

将示例域名替换为真实域名。使用 systemd 或其他进程管理工具分别持续运行两个进程，工作目录均为项目的 `backend`，解释器来自项目 Conda 环境：

```bash
# HTTP 服务
/path/to/project/backend/.conda-env/bin/waitress-serve --listen=127.0.0.1:8185 config.wsgi:application

# 知识文件解析队列
/path/to/project/backend/.conda-env/bin/python manage.py knowledge_worker
```

Nginx 静态目录指向 `frontend/dist`，API 和地图代理转发至 8185。下面配置应放入已经配置 TLS 的 HTTPS server 块：

```nginx
root /path/to/project/frontend/dist;
index index.html;
client_max_body_size 21m;

location / {
    try_files $uri $uri/ /index.html;
}
location /api/ {
    proxy_pass http://127.0.0.1:8185;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
}
location /_AMapService/ {
    proxy_pass http://127.0.0.1:8185;
    proxy_set_header Host $host;
    proxy_read_timeout 30s;
}
```

后端需要对 `runtime/` 和 `data/知识图谱/` 有写权限。开放 443 端口并配置域名证书。请求 `/api/health/` 可检查 HTTP 服务状态。

## 目录

- `frontend/`：地图工作台与图谱组件。
- `backend/`：接口、栅格计算、模型调用及知识任务。
- `data/`：边界、图谱和栅格清单。
- `shared/`：知识图谱 schema。
- `tools/prepare_github.py`：本机发布包生成与私有凭据扫描工具。

完整本地开发目录可以运行 `backend/.conda-env/python.exe tools/prepare_github.py` 生成源码包。该工具需要完整数据和本机配置，普通仓库克隆用于运行项目时无需执行。

