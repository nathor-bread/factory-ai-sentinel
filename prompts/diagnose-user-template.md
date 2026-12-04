请根据以下信息给出诊断建议。

# 异常上下文
```json
{context_json}
```

# 知识库参考（只能基于这些作答）
{knowledge_text}

# 可引用的知识库编号（白名单，不得引用此列表外的编号）
{id_whitelist}

注意：如果你的建议涉及的处置流程在本知识库中**没有对应的 SOP 编号**，
请把 sop_ref 设为 null，并在 knowledge_gap 里说明"缺少XX处置SOP"。
严禁引用不存在的编号。

请按系统提示的 JSON 格式输出诊断建议。