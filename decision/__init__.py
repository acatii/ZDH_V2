"""decision：值班经理行为树抢占 + 精力大周期状态机 + 临时拉黑 TTL；只依赖 core 与 roadbook 的只读 EdgeBook，禁止依赖 skills 内部实现与任何 IO。"""
