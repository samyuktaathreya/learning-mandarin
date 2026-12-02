import json, pathlib
p = pathlib.Path("data_pipelines/textbook/new_grammar_scripts_11_21/level_exempt_rules.json")
add = {
 "ASGI9WXT": "Advanced yes-no questions with ma (basic use is HSK 1)",
 "ASGM055L": "Already with just le (covered by HSK 1 le rules)",
 "ASGUD81S": "Two words for but (word levels decide)",
 "ASGXVEAR": "Wanting with yao (HSK 1 use)",
 "ASGWNEYM": "Emphasizing quantity with dou (tagged on nearly every dou)",
 "ASGZH7K3": "Affirmative-negative question (HSK 1 use)",
 "ASGID0E8": "Special verbs with hen (HSK 1 use)",
 "ASGSZ0HP": "With gen (HSK 1 use)",
 "ASGA8NIB": "Choices with haishi (HSK 1 use)",
 "ASG35T4H": "Difficult with nan",
 "ASGQJJYO": "one-word: gang", "ASG1NAXO": "one-word: chabuduo", "ASGDF1F7": "one-word: ting",
 "ASG49BE6": "one-word: gou", "ASGECD0E": "one-word: buyong", "ASG3ROPY": "one-word: haoxiang",
 "ASGV01X9": "one-word: yinggai", "ASGQ1KOY": "one-word: gangcai", "ASGN8C8R": "one-word: zhi",
 "ASG6SPYK": "one-word: keyi",
 "ASG3544U": "one-word: zui", "ASGNVE15": "one-word: yiqi", "ASGNXI27": "one-word: yijing",
 "ASGAD070": "one-word: wang", "ASG4NIPB": "one-word: geng", "ASGK904U": "one-word: di",
 "ASGP000J": "one-word: yizhi", "ASGXJPJS": "one-word: zongshi", "ASG700A5": "one-word: zhongyu",
 "ASGQGJXT": "one-word: weile", "ASG4NDHB": "one-word: youde", "ASGII66E": "one-word: laoshi",
 "ASGY0UDC": "one-word: houlai", "ASG6HYOU": "one-word: huozhe", "ASG98C1A": "one-word: zhiyao",
 "ASGJPQ0Q": "one-word: kanlai", "ASG8KUHG": "one-word: conglai (always)", "ASG8NM5E": "one-word: conglai (never)",
 "ASG4FB55": "one-word: yushi", "ASGL90MR": "one-word: youyu", "ASGKWV6F": "one-word: shenzhi",
 "ASGN4S8O": "one-word: yaoshi", "ASGDK0BR": "one-word: jiujing", "ASGA632B": "one-word: zaiyu",
 "ASGRBC43": "one-word: yiwei", "ASGOWBSL": "one-word: suoyou", "ASGG4BX9": "one-word: jiran",
 "ASGUEFAL": "one-word: yinci", "ASGGJA6A": "one-word: zhide", "ASG1CEA8": "one-word: laizi",
 "ASGD1LNT": "one-word: qizhong", "ASGD4BA3": "one-word: kongpa", "ASG0D90L": "one-word: jingran",
 "ASGCPDSR": "one-word: quan", "ASGEG2QB": "one-word: que",
}
data = json.loads(p.read_text(encoding="utf-8"))
new = [k for k in add if k not in data]
for k in new:
    data[k] = add[k]
p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"added {len(new)}, total {sum(not k.startswith('_') for k in data)}")