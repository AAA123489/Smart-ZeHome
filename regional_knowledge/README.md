# 择居本地资料

[公开资料档案](../data/relocation_sources.json) 保存上海、深圳、杭州、成都和南京的 37 条资料。招聘报价保留公司、适用经验和发布来源，合租挂牌保留小区、卧室及挂牌价。生活费取同一公开预算模型的单人基础月支出减房租。

[原地区薪资资料](../data/calibrated_salaries.jsonl) 有 23,662 条，覆盖 61 城和 44 个岗位方向，已保留在随课 Chroma 中。公开岗位不足时，查档工具按条件补充地区薪资参考。计算按有出处的岗位报价和支出资料进行。

`mcp_server.py` 通过 stdio 发布查档工具。工具先按城市和类别筛选，查薪资时还匹配岗位及经验。筛选结果能放进上限时直接返回，候选更多时用本地 BGE 向量选取更相关的档案。Researcher 每座城市每类最多取 5 条，原始金额交给标准化步骤统一成元/月。

课程随附两个集合和 BGE 模型。更新公开档案 JSON 后，在本章 `code/` 下运行建库命令，它会更新公开集合。用成都合租查询比较 `--limit 3` 和 `--limit 5` 的命中条数。

```powershell
python -m regional_knowledge.local_data --build
python -m regional_knowledge.local_data --query "成都 合租月租" --city 成都 --kind rent --limit 5
python -m regional_knowledge.local_data --query "上海 AI算法工程师 应届生 薪资" --city 上海 --kind salary --job AI算法工程师 --experience 应届生 --limit 5
```

