"""world_model：世界模型唯一写入口（双阶段定位 + VR 夹边 + 决策前预测），产出只读 WorldSnapshot；只依赖 core 与 config，禁止依赖 decision/skills。"""
