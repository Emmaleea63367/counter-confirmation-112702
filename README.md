# 便民终端的本人确认与办理接续

终端、本人认证方与退费办理方保留各自的回执。材料采用已核验的通行密钥确认元数据，无通行密钥材料。办理参考号属于办理方，业务动作号由草稿系统提供。

资料中的对象、身份及记录均为虚构。各来源使用 UTF-8 JSON Lines，一行是一个原始对象。`seq` 是全局到达序号，按演练资料的可知顺序排列。事实发生时刻、确认时刻与适用时段以同行中的独立字段为准，用相对演练起点的整数分钟表达。JSON `null` 保留来源的缺省或未确认值。除非来源明确使用相同标识，编号只在所属来源和实体域内有意义。

## 来源

- `sources/drafts.jsonl`　draft/rev 标识草稿修订，desk 标识终端，intents 含明确动作事实。handover 为窗口交接编号。
- `sources/credentials.jsonl`　认证端核验的通行密钥登记。有效期使用演练分钟，active 与 lost 标记该修订的登记状态。
- `sources/confirmations.jsonl`　本人认证结果。action、draft_rev 和 challenge 定位被确认的待办，confirmed_at 是认证端确认时间。
- `sources/provider.jsonl`　办理方回执，unknown 表示暂时不可查询，absent 表示确认没有执行。executed 是受理或兑现时刻。

## 查看记录

使用 Python 3.11.2 标准库，无需安装第三方包。以下命令列出可读取的来源、查看单个来源记录并检查资料格式。读取命令按输入顺序输出 JSON，可通过 `--through` 限制已到达的记录。

```bash
python3 source_records.py
python3 source_records.py drafts
python3 -m unittest discover -s tests -v
```
