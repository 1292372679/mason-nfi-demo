# 结构化多空 Alpha · 模拟盘

黑盒复刻公开前端展示的设计, 纯模拟, OKX 公开数据, 无密钥不下单。
引擎 A 做多 HYPE (EMA30 锚价/迟滞死区±5%/动态杠杆0.4-1.4x),
引擎 B 做空 30 个高 FDV 山寨 (0.75x/单币3%/1.5x削峰/阶梯止盈/负费率哨兵),
双边上限 2.5x, 回撤 30% 暂停抄底。2000U 本金。

Railway: Root Directory = alpha-trader, 挂 Volume 到 /data, 生成域名后看 /status。
启动命令: python3 main.py (Dockerfile 已含)
