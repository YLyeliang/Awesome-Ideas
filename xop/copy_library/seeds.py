from __future__ import annotations

from typing import Any

DEFAULT_GROWTH_HASHTAGS = "#蓝V互关 #互关 #美股交流"

DEFAULT_CATEGORIES: list[dict[str, Any]] = [
    {
        "slug": "market_brief",
        "name": "实时市场锦报",
        "description": "账号主体：结合 InvestCool 最新每日锦报（.md）与 Yahoo/CNBC RSS，由 agy helium 生成，带可量化数字锚点。",
        "mode": "ai_live",
        "enabled": True,
        "weight": 60,
        "min_per_day": 0,
        "max_per_day": 6,
        "hashtags": "",
        "prompt_hint": "聚焦纳斯达克、Mag7、AI/半导体、美债利率与宏观数据，务必带 2-4 个可核验的量化数字，不要加 # 标签。",
        "sort_order": 10,
    },
    {
        "slug": "community_growth",
        "name": "蓝V互关增长",
        "description": "非账号主体：每天保底且最多 1 条，用于认识同类美股/科技/AI 关注者，带相关话题标签。",
        "mode": "library",
        "enabled": True,
        "weight": 15,
        "min_per_day": 1,
        "max_per_day": 1,
        "hashtags": DEFAULT_GROWTH_HASHTAGS,
        "prompt_hint": "写成自然真诚的中文蓝V交朋友/互关短句，贴近美股/AI/科技投资者语气，不油腻不刷屏。",
        "sort_order": 20,
    },
    {
        "slug": "discipline_note",
        "name": "投资纪律随笔",
        "description": "长期主义、仓位管理、财报阅读习惯与交易复盘，弱化短期噪音。",
        "mode": "library",
        "enabled": True,
        "weight": 15,
        "min_per_day": 0,
        "max_per_day": 1,
        "hashtags": "",
        "prompt_hint": "短句写一条投资纪律或仓位管理体会，理性克制，不要鸡汤，不要加 # 标签。",
        "sort_order": 30,
    },
    {
        "slug": "qa_prompt",
        "name": "互动提问",
        "description": "轻量开放式提问，吸引评论区交流美股、AI 与科技公司观点。",
        "mode": "library",
        "enabled": True,
        "weight": 10,
        "min_per_day": 0,
        "max_per_day": 1,
        "hashtags": "",
        "prompt_hint": "围绕美股、纳指、AI 算力或财报提一个具体且容易回答的讨论问题，不要加 # 标签。",
        "sort_order": 40,
    },
]

DEFAULT_ITEMS: dict[str, list[str]] = {
    "community_growth": [
        "蓝V报个到，平时主要跟踪美股、纳指100、AI和半导体财报。\n想多认识同样做长期研究的中文朋友，留言或关注必回关。",
        "最近整理美股科技股观察清单，顺便扩扩同频圈子。\n如果你也关注AI算力、云巨头和宏观利率，蓝V互关交个朋友。",
        "坚持每天记录市场数据和财报观察，不喊单只交流逻辑。\n同频蓝V朋友欢迎互关，看到都会回，平时多在评论区碰撞观点。",
        "刷到就是缘分，这边长期聊美股、科技股和交易纪律。\n想把信息流里的有效交流多留一点，蓝V互关，理性交朋友。",
        "建个小坐标：偏爱基本面、现金流和半导体周期研究。\n同样看美股和AI赛道的蓝V朋友，欢迎互关，看到消息会及时回。",
        "每天都在跟美股盘面和重要宏观数据，一个人看容易有盲区。\n蓝V朋友互关一下，多一个靠谱视角比多看十条噪音强。",
    ],
    "discipline_note": [
        "复盘时最容易忽视的一点：买对公司和买对价格是两件事。\n再好的长期逻辑，没有提前写好仓位上限和加仓条件，波动一来还是会变形。",
        "看财报我习惯先翻自由现金流和资本开支，最后才看利润表标题。\n增速可以靠预期撑一季，现金流很难长期讲故事。",
        "市场情绪越一致的时候，越值得把仓位表拿出来核对一遍。\n留足缓冲现金，不是为了预测下跌，而是为了下跌时还有选择权。",
        "把每天必看的核心变量压到 3 到 5 个，信息焦虑会少一大半。\n噪音越少，执行原计划反而越容易。",
        "亏损最贵的从来不是单次判断失误，而是没有止错条件、让小问题拖成大回撤。\n先管住下行风险，回报才有机会慢慢复利。",
    ],
    "qa_prompt": [
        "聊个实际问题：如果现在要从美股科技权重里挑 1 个你未来一年最愿意耐心拿住的，你会选谁？原因是什么？",
        "看 AI 算力链，大家现在更盯上游芯片交付，还是更看下游云厂的付费转化和资本开支回报？",
        "面对利率反复波动，你平时会提前留多少现金缓冲，还是更倾向于满仓定投硬扛波动？",
        "过去一季哪家公司的财报最让你意外（不管是超预期还是低于预期）？评论区交流一下。",
        "做美股研究你平时最常看哪一两个信息源？想把自己的日常跟踪清单再精简精简。",
    ],
}
