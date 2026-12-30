"""RDM 槽位抽取 —— 轻量确定性 NER + 数值/算式解析。

原先三个高频工具的槽位抽取都是内联在 rdm.py 里的短函数：
城市只认 36 个、数字只认阿拉伯数字、算式只认阿拉伯写法。
这里把它们收拢成独立模块并补上泛化能力：

- 城市：扩展地名表（~250 个城市）+ 「XX市/县/区」后缀兜底，支持「北京市」等写法
- 数字：阿拉伯数字 + 中文数字（一百二十三、三点五、两万）
- 算式：中文运算词（乘/乘以/加上/减去/除以）、x/X 乘号、中文数字混合算式
- 单位：单位别名归一（公里/千米/km、℃/°C、公斤/千克/kg 等）

纯规则、无模型、无网络，微秒级；抽取失败仍返回空参数，由 RDM 升级给 LLM。
"""

from __future__ import annotations

import re

# ─── 城市地名表 ──────────────────────────────────────────

CITY_NAMES: list[str] = [
    # 直辖市 / 省会 / 自治区首府
    "北京", "上海", "天津", "重庆", "广州", "深圳", "杭州", "成都", "武汉", "南京",
    "西安", "苏州", "郑州", "长沙", "青岛", "大连", "厦门", "宁波", "济南", "合肥",
    "福州", "昆明", "哈尔滨", "沈阳", "长春", "石家庄", "太原", "南昌", "贵阳", "南宁",
    "海口", "兰州", "乌鲁木齐", "拉萨", "西宁", "银川", "呼和浩特",
    # 江苏
    "无锡", "常州", "南通", "徐州", "扬州", "镇江", "泰州", "盐城", "淮安", "连云港",
    "宿迁", "昆山", "江阴", "宜兴",
    # 浙江
    "温州", "嘉兴", "绍兴", "金华", "台州", "湖州", "衢州", "舟山", "丽水", "义乌",
    # 广东
    "佛山", "东莞", "珠海", "中山", "惠州", "汕头", "韶关", "湛江", "肇庆", "江门",
    "茂名", "清远", "揭阳", "梅州", "潮州", "河源", "阳江", "汕尾", "云浮",
    # 山东
    "烟台", "潍坊", "临沂", "淄博", "济宁", "泰安", "威海", "日照", "德州", "聊城",
    "滨州", "菏泽", "枣庄", "东营",
    # 河南
    "洛阳", "开封", "新乡", "安阳", "许昌", "平顶山", "南阳", "信阳", "商丘", "周口",
    "驻马店", "焦作", "濮阳", "三门峡", "漯河", "鹤壁",
    # 河北
    "唐山", "保定", "廊坊", "沧州", "邯郸", "邢台", "秦皇岛", "张家口", "承德", "衡水",
    # 山西
    "大同", "长治", "临汾", "运城", "晋中", "忻州", "阳泉", "吕梁",
    # 内蒙古
    "包头", "鄂尔多斯", "赤峰", "通辽", "呼伦贝尔", "乌兰察布", "巴彦淖尔",
    # 辽宁
    "鞍山", "抚顺", "本溪", "丹东", "锦州", "营口", "阜新", "辽阳", "盘锦", "铁岭",
    "朝阳", "葫芦岛",
    # 吉林
    "吉林", "四平", "通化", "松原", "白城", "延吉",
    # 黑龙江
    "齐齐哈尔", "牡丹江", "佳木斯", "大庆", "伊春", "鸡西", "鹤岗", "双鸭山", "七台河", "绥化", "黑河",
    # 安徽
    "芜湖", "蚌埠", "淮南", "马鞍山", "淮北", "铜陵", "安庆", "黄山", "滁州", "阜阳",
    "宿州", "六安", "亳州", "池州", "宣城",
    # 福建
    "泉州", "漳州", "莆田", "三明", "南平", "龙岩", "宁德",
    # 江西
    "景德镇", "萍乡", "九江", "新余", "鹰潭", "赣州", "吉安", "宜春", "抚州", "上饶",
    # 湖北
    "黄石", "十堰", "宜昌", "襄阳", "鄂州", "荆门", "孝感", "荆州", "黄冈", "咸宁",
    "随州", "恩施",
    # 湖南
    "株洲", "湘潭", "衡阳", "邵阳", "岳阳", "常德", "张家界", "益阳", "郴州", "永州",
    "怀化", "娄底", "湘西",
    # 广西
    "柳州", "桂林", "梧州", "北海", "防城港", "钦州", "贵港", "玉林", "百色", "贺州",
    "河池", "来宾", "崇左",
    # 海南
    "三亚", "儋州",
    # 四川
    "自贡", "攀枝花", "泸州", "德阳", "绵阳", "广元", "遂宁", "内江", "乐山", "南充",
    "眉山", "宜宾", "广安", "达州", "雅安", "巴中", "资阳", "阿坝", "甘孜", "凉山",
    # 贵州
    "六盘水", "遵义", "安顺", "毕节", "铜仁", "黔东南", "黔南", "黔西南",
    # 云南
    "曲靖", "玉溪", "保山", "昭通", "丽江", "普洱", "临沧", "楚雄", "大理", "文山",
    "西双版纳",
    # 西藏
    "日喀则", "昌都", "林芝", "山南", "那曲",
    # 陕西
    "铜川", "宝鸡", "咸阳", "渭南", "延安", "汉中", "榆林", "安康", "商洛",
    # 甘肃
    "嘉峪关", "金昌", "白银", "天水", "武威", "张掖", "平凉", "酒泉", "庆阳", "定西",
    "陇南",
    # 青海 / 宁夏 / 新疆
    "海东", "石嘴山", "吴忠", "固原", "中卫", "克拉玛依", "吐鲁番", "哈密", "昌吉",
    "库尔勒", "喀什", "伊宁", "阿克苏", "和田", "石河子",
]

_CITY_SET = set(CITY_NAMES)
_CITY_ALT = sorted(CITY_NAMES, key=len, reverse=True)
CITY_PATTERN = re.compile("(" + "|".join(re.escape(name) for name in _CITY_ALT) + ")")
_CITY_SUFFIX_RE = re.compile(r"([\u4e00-\u9fa5]{2,6}?)(?:市|自治州|地区|盟)")
_CITY_STOP_SUFFIX = ("城", "超", "门", "上", "股", "楼", "夜", "菜", "集", "都", "闹", "省", "全", "本", "该", "各")


def extract_city(text: str) -> str | None:
    """抽取城市名：先查地名表，再用「XX市/县/区」后缀兜底。"""
    if not text:
        return None
    m = CITY_PATTERN.search(text)
    if m:
        return m.group(1)
    m = _CITY_SUFFIX_RE.search(text)
    if m:
        name = m.group(1)
        if name in _CITY_SET:
            return name
        if len(name) >= 2 and not name.endswith(_CITY_STOP_SUFFIX) and name not in ("哪个", "什么", "哪个城", "哪个地"):
            return name
    return None


# ─── 中文数字 ────────────────────────────────────────────

_CN_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "贰": 2, "三": 3, "叁": 3,
    "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6, "七": 7, "柒": 7,
    "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_UNITS: dict[str, int] = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000, "万": 10000, "亿": 100000000}
_CN_NUM_CHARS = set(_CN_DIGITS) | set(_CN_UNITS) | {"点"}
# 这些是常用词里的数字字，不是数值
_CN_NON_NUMERIC = {
    "一下", "一些", "一起", "一直", "一样", "一定", "一般", "一边", "一切", "一会",
    "一会儿", "一点", "有点", "一点点", "一共", "一样儿", "一下子", "一边儿",
    "千万", "万一", "十分", "十分之", "百分", "百分之",
}
_CN_NUMERIC_NEIGHBORS = set("+-*/().") | set("公里千米米英里厘毫千克公斤磅摄氏度华氏度℃℉") | set("0123456789")


def _parse_cn_integer(s: str) -> int | None:
    if not s:
        return None
    total = 0
    section = 0
    number = 0
    seen = False
    for ch in s:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            seen = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            seen = True
            if unit >= 10000:
                section = (section + number) * unit
                total += section
                section = 0
                number = 0
            else:
                if number == 0 and unit == 10:
                    number = 1
                section += number * unit
                number = 0
        else:
            return None
    return total + section + number if seen else None


def cn_to_number(text: str) -> float | None:
    """把中文数字串转成数值：一百二十三 → 123，三点五 → 3.5，两万 → 20000。"""
    if not text:
        return None
    if "点" in text:
        left, _, right = text.partition("点")
        left_val = _parse_cn_integer(left) if left else 0
        if left_val is None:
            return None
        frac_digits = []
        for ch in right:
            if ch not in _CN_DIGITS:
                return None
            frac_digits.append(str(_CN_DIGITS[ch]))
        if not frac_digits:
            return float(left_val)
        return float(f"{left_val}.{''.join(frac_digits)}")
    val = _parse_cn_integer(text)
    return float(val) if val is not None else None


def _neighbor_is_numeric(text: str, index: int, step: int) -> bool:
    i = index
    while 0 <= i < len(text) and text[i].isspace():
        i += step
    if not (0 <= i < len(text)):
        return False
    return text[i] in _CN_NUMERIC_NEIGHBORS


def extract_number(text: str) -> float | None:
    """从文本抽第一个数值：阿拉伯数字优先，其次中文数字。"""
    if not text:
        return None
    m = re.search(r"\d+(?:\.\d+)?", text)
    if m:
        return float(m.group(0))
    for m in re.finditer(r"[零〇一二两三四五六七八九十百千万亿点]+", text):
        token = m.group(0)
        if token in _CN_NON_NUMERIC:
            continue
        if len(token) == 1 and token in ("一", "零", "〇", "十"):
            # 单独的「一 / 十」只有紧邻数字、运算符或单位时才算数值
            if not (_neighbor_is_numeric(text, m.start() - 1, -1) or _neighbor_is_numeric(text, m.end(), 1)):
                continue
        value = cn_to_number(token)
        if value is not None:
            return value
    return None


# ─── 算式解析 ────────────────────────────────────────────

_MATH_WORDS: list[tuple[str, str]] = [
    ("乘以", "*"), ("乘上", "*"), ("乘", "*"),
    ("除以", "/"), ("除", "/"),
    ("加上", "+"), ("加", "+"),
    ("减去", "-"), ("减", "-"),
    ("×", "*"), ("÷", "/"),
]


def _format_number(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return ("%f" % value).rstrip("0").rstrip(".")


def extract_math_expression(text: str) -> str:
    """把中文算式（含中文数字、运算词）规整成可执行表达式；失败返回空串。"""
    if not text:
        return ""
    s = text.strip()
    for word, op in _MATH_WORDS:
        s = s.replace(word, f" {op} ")
    # x / X 只在数字或括号之间视作乘号，避免误伤英文单词
    s = re.sub(r"(?<=[\d\)])\s*[xX]\s*(?=[\d\(])", " * ", s)

    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isdigit() or ch in "+-*/().":
            out.append(ch)
            i += 1
            continue
        if ch in _CN_NUM_CHARS:
            j = i
            while j < n and s[j] in _CN_NUM_CHARS:
                j += 1
            token = s[i:j]
            value: float | None = None
            if token not in _CN_NON_NUMERIC:
                has_context = (
                    len(token) > 1
                    or _neighbor_is_numeric(s, i - 1, -1)
                    or _neighbor_is_numeric(s, j, 1)
                )
                if has_context:
                    value = cn_to_number(token)
            if value is not None:
                out.append(_format_number(value))
            else:
                out.append(" ")
            i = j
            continue
        out.append(" ")
        i += 1

    expr = re.sub(r"\s+", "", "".join(out))
    expr = expr.strip("+-*/")
    if not expr or not re.search(r"\d", expr):
        return ""
    if not re.fullmatch(r"[0-9+\-*/().]+", expr):
        return ""
    # 去掉连续运算符里的多余符号（如 "23 + " 被清理后残留）
    if re.search(r"[+\-*/]{2,}", expr):
        expr = re.sub(r"[+\-*/]+", lambda m: m.group(0)[0] if m.group(0)[0] in "+-" else "*", expr)
    return expr


# ─── 单位换算 ────────────────────────────────────────────

UNIT_ALIASES: dict[str, str] = {
    "公里": "kilometer", "千米": "kilometer", "km": "kilometer",
    "英里": "mile", "mi": "mile",
    "厘米": "centimeter", "公分": "centimeter", "cm": "centimeter",
    "毫米": "millimeter", "mm": "millimeter",
    "米": "meter", "m": "meter",
    "千克": "kilogram", "公斤": "kilogram", "kg": "kilogram",
    "克": "gram", "g": "gram",
    "磅": "pound", "lb": "pound",
    "摄氏度": "celsius", "℃": "celsius", "°c": "celsius", "度": "celsius",
    "华氏度": "fahrenheit", "℉": "fahrenheit", "°f": "fahrenheit",
}


def extract_convert_args(text: str) -> dict:
    """抽取「数值 + 源单位 + 目标单位」。"""
    if not text:
        return {}
    value = extract_number(text)
    if value is None:
        return {}
    lowered = text.lower()
    spans: list[tuple[int, int, str]] = []
    for token, canonical in UNIT_ALIASES.items():
        start = 0
        while True:
            idx = lowered.find(token, start)
            if idx < 0:
                break
            spans.append((idx, len(token), canonical))
            start = idx + 1
    spans.sort(key=lambda s: (s[0], -s[1]))

    seen: list[str] = []
    covered_until = -1
    for idx, length, canonical in spans:
        if idx < covered_until:
            continue
        covered_until = idx + length
        if canonical in seen:
            continue
        seen.append(canonical)
    if len(seen) < 2:
        return {}
    return {"value": value, "fromName": seen[0], "toName": seen[1]}


def extract_weather_args(text: str) -> dict:
    city = extract_city(text)
    return {"city": city} if city else {}
