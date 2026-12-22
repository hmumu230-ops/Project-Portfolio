"""生产单进程伺服：API + 前端静态页，一个 python 进程复刻 nginx 拓扑。

为什么需要它：docker 版拓扑里 nginx 干三件事——伺服静态文件、
把 /api 反代给后端、找不到的路径回退 index.html（React Router 是 history 模式）。
在没有 Docker 的机器上（演示本机、裸服务器），没必要装 nginx：
FastAPI 自己加一段 SPA 回退挂载就能做完全一样的事。

用法：
    cd market-sim
    .venv/Scripts/python scripts/serve_prod.py            # 默认 127.0.0.1:8000
    .venv/Scripts/python scripts/serve_prod.py --port 80

环境变量（和 docker 版完全一致，不多不少）：
    MARKET_SIM_TENANT   租户 id（默认 demo_company）
    DATABASE_URL        数据库地址（缺省 SQLite 文件，零依赖起步）
    MARKET_SIM_LLM_MODE real 用真实大模型；缺省 fake（离线假模型，不花钱）

前提：web/dist 已经构建好（cd web && VITE_USE_MOCK=false npm run build）。
"""

import argparse
import sys
from pathlib import Path

import uvicorn
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from market_sim.api.app import create_app


class SPAStaticFiles(StaticFiles):
    """带 SPA 回退的静态文件：路径不存在时回退 index.html。

    和 nginx.conf 里的 try_files $uri $uri/ /index.html 是同一个意思——
    /runs/xxx 这样的路径在磁盘上没有文件，但它是一个前端路由，
    要把 index.html 返回给浏览器，让 React Router 接手。
    """

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        # 必须捕 starlette 的异常：fastapi.HTTPException 是它的子类，
        # 捕子类接不住 StaticFiles 抛出的父类实例——第一版就栽在这（SPA 回退 404）。
        except StarletteHTTPException as exc:
            if exc.status_code == 404:
                return await super().get_response("index.html", scope)
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description="彩排 · 生产单进程伺服（API + 前端）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址；对局域网暴露用 0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--dist",
        default=str(Path(__file__).resolve().parent.parent / "web" / "dist"),
        help="前端构建产物目录（默认 web/dist）",
    )
    args = parser.parse_args()

    dist = Path(args.dist)
    if not (dist / "index.html").exists():
        print(f"找不到前端构建产物：{dist / 'index.html'}")
        print("先构建：cd web 后运行 npm run build（真实后端模式设 VITE_USE_MOCK=false）")
        return 1

    # create_app 自己读 MARKET_SIM_TENANT / DATABASE_URL 等环境变量——
    # 和 docker 版同一个 app，只是外面多罩一层 SPA 静态伺服。
    app = create_app()
    # 挂载顺序就是匹配顺序：API 路由在 create_app 里先注册，
    # 这个 "/" 挂载只接住 API 之外的所有路径——等价于 nginx 的两个 location。
    app.mount("/", SPAStaticFiles(directory=str(dist), html=True), name="spa")

    print(f"前端产物：{dist}")
    print(f"彩排启动在 http://{args.host}:{args.port}（API 和网页同端口）")
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
