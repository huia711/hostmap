# hostmap

在评测沙盒里用源站地址（如 `https://www.zhihu.com/`）打开 web_replica 的复刻网站。

## 安装（每台评测沙盒一次，需要 root）

```sh
curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh
```

精简的 Alpine 镜像先执行 `apk add curl`（busybox 的 wget 走不了沙盒代理的 https）；缺 python3 时安装脚本会自己装。

装好后，沙盒里的浏览器直接打开源站地址即可，不用加启动参数。安装输出会列出每个站的入口地址。

## 每道题开始前（可选）

```sh
curl -s "http://127.0.0.1/__hostmap/round?episode=<回合号>&scope=<题号>"
```

不调用时，所有请求都用同一个回合。一台沙盒同一时间跑一道题；要并行就多开几台。

## 其他命令

```sh
python3 /opt/hostmap/hostmap.py check    # 逐站打开入口页自检
python3 /opt/hostmap/hostmap.py status
python3 /opt/hostmap/hostmap.py down     # 还原 /etc/hosts 和证书
```

## 不装工具：直接用沙盒地址

`directory.json` 的 `sites` 里每个站有 `url`（入口的沙盒地址）和 `episode_cookie`。浏览器直接打开 `url` 即可，页面里的链接都留在这个地址上。要判分时，开题前给这个地址设 HttpOnly cookie：`<episode_cookie>=<回合号>`，需要时加 `bench_scope=<题号>`。站点换沙盒后地址会变，开题前重新读一次。

## 说明

- 站点会换沙盒，`directory.json` 随之更新；转发程序每分钟读一次，自动跟上，不用重装。
- 本地根证书在这台沙盒里生成，私钥不离开这台机器。只装在评测沙盒里，不要装在日常使用的电脑上。
- 评测沙盒要能访问 `directory.json` 里的站点地址（同一沙盒平台默认可以）。
