# DEPLOY.md —— 部署指南（A3 配菜）

把 market-sim 跑在一台真实服务器上，让飞书机器人 7×24 在线。
**这不是一键脚本**——买服务器、装 Docker、配密钥都要你手动来，本文档按顺序告诉你每一步干什么、为什么。

## 0. 先想清楚要不要部署

| 你的情况 | 建议 |
|---|---|
| 只是录作品集演示视频 | **不用部署**——本机 `docker compose up` 就够，视频里看不出来 |
| 想让面试官随时能戳机器人 | 需要一台一个月几十块钱的服务器 |

费用量级：最便宜的云服务器（1C2G 或 2C2G）约 **¥30~60/月**。大模型继续用免费档就是 ¥0。

## 1. 买服务器

任何一家云厂商（阿里云/腾讯云/华为云）最便宜的 Linux 实例都行：

- 配置：1C2G 起步（2C2G 更稳，前端构建吃内存）
- 系统：**Ubuntu 22.04**
- 带宽：按量付费或 1Mbps 都够（飞书长连接是出站连接，不需要大带宽）
- 安全组/防火墙：开放 **22**（SSH）和 **8000**（API+网页）两个端口

## 2. 装 Docker

```bash
# 一行官方脚本（Ubuntu）
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # 免 sudo 用 docker，重新登录后生效
```

验证：`docker run hello-world` 能打出一行欢迎语。

## 3. 把代码弄上去

```bash
git clone <你的仓库地址> market-sim-repo
cd market-sim-repo/market-sim
```

## 4. 配密钥（SECURITY.md 的红线全在这里落实）

```bash
cp .env.example .env
chmod 600 .env        # 只有你自己能读
nano .env             # 填入 SILICONFLOW_API_KEY、FEISHU_APP_ID、FEISHU_APP_SECRET
```

**服务器上尤其不能把 .env 提交进任何公开地方**——它已经有了 `.gitignore` 保护，别去掉。

## 5. 启动

```bash
docker compose up -d          # api + web
docker compose ps             # 两个服务都该是 running
curl http://localhost:8000/api/health   # 健康检查返回 ok 就成了
```

启动飞书机器人（可选，不启用就是纯网页版）：

```bash
docker compose --profile bot up -d
docker compose logs -f bot    # 看到「飞书长连接已建立」就说明机器人上线了
```

## 6. 验证

1. 浏览器打开 `http://<服务器IP>:8000` 应该看到网页版
2. 飞书里给机器人发「你好」，收到自我介绍回复
3. 发「帮我看看榨汁杯」，几分钟到十几分钟后收到报告卡片

## 7. 日常运维

```bash
docker compose logs -f api     # 看日志（里面不该出现密钥——SECURITY.md 红线）
docker compose restart api     # 重启
git pull && docker compose up -d --build   # 更新代码后重建
```

**数据持久化**：SQLite 在 `data/` 目录（compose 里挂的卷），备份只要拷贝这个目录。

## 8. 常见坑

| 症状 | 原因和处理 |
|---|---|
| 机器人没反应 | `docker compose logs bot` 看是否凭证错误；飞书后台事件订阅要开「长连接」模式（FEISHU_SETUP.md 第 4 步） |
| 免费模型超时多 | 硅基流动免费档限速，属正常现象，重试会成功；高峰期（晚 8~11 点）更明显 |
| 内存爆 | 1C2G 构建前端可能 OOM；在本机 `npm run build` 后用镜像启动，或升级 2C2G |

## 9. 本文档没覆盖的（如实说明）

- **HTTPS 域名**：演示够用 IP 直连；要认真运营需要自己买域名 + Caddy/nginx 反代，超出本文档范围
- **真实部署验证**：作者写本文档时**没有真的买服务器部署**——步骤按标准 Docker 实践编写，可能有个别命令需要按你的云厂商实际情况微调。这是诚实的局限性说明，不是省略
