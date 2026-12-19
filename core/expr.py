"""
安全算式求值

用途有两个：
  1. YAML 中直接写算式（如 stop_time: 5.0*24*3600.0），读取时自动求值；
  2. 仿真结果列的定义（如 COP: "safe_div(Q_HP_W, Power_HP_W)"）。

只允许数字、算术运算、白名单函数和已登记的列名，不做任何 attribute 访问或调用注入。
"""
import ast
import operator

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _safe_div(a: float, b: float) -> float:
    """除零保护：|b| < 1e-9 时返回 0.0（与旧引擎的 COP 处理一致）"""
    return 0.0 if abs(b) < 1e-9 else a / b


_FUNCS = {"safe_div": _safe_div, "min": min, "max": max, "abs": abs, "round": round}

_ARITH_CHARS = set("0123456789.+-*/%() \t")
_ARITH_OPERATORS = set("+-*/%")


def looks_like_arithmetic(text: str) -> bool:
    """
    判断字符串是否是纯数字算式。

    必须只含数字/小数点/运算符/括号，且真的含运算符和数字，
    避免把版本号、文件名（如 v1.0、FMU_HP_2）误当成算式。
    """
    if not text:
        return False
    return (set(text) <= _ARITH_CHARS
            and bool(set(text) & _ARITH_OPERATORS)
            and any(c.isdigit() for c in text))


def evaluate(expr: str, names: dict = None) -> float:
    """
    对算式求值
    :param expr: 算式文本
    :param names: 允许在算式中引用的名称 -> 数值（未登记的名称会报错）
    :return: 浮点结果

    AST 按算式文本缓存（结果列每行都要重算，解析一次即可），因此对同一算式
    反复调用只花遍历开销。
    """
    names = names or {}
    try:
        return float(_walk(_parse_cached(expr), names, expr))
    except SyntaxError as exc:
        raise ValueError(f"算式语法错误: {expr!r} ({exc.msg})") from exc


_AST_CACHE: dict = {}


def _parse_cached(expr: str):
    """解析一次并缓存 AST（同一文本的 SyntaxError 也缓存，避免重复抛）"""
    hit = _AST_CACHE.get(expr)
    if hit is None:
        try:
            hit = ("ok", ast.parse(expr, mode="eval").body)
        except SyntaxError as exc:
            hit = ("err", exc.msg)
        _AST_CACHE[expr] = hit
    status, payload = hit
    if status == "err":
        raise ValueError(f"算式语法错误: {expr!r} ({payload})")
    return payload


def _walk(node, names: dict, expr: str):
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        raise ValueError(f"不支持的常量: {node.value!r}")
    if isinstance(node, ast.Name):
        if node.id in _FUNCS:
            raise ValueError(f"函数 {node.id} 不能单独使用: {expr!r}")
        if node.id not in names:
            available = ", ".join(sorted(names)) or "无"
            raise ValueError(f"算式中出现未知名称 '{node.id}'（可用: {available}）")
        return names[node.id]
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_walk(node.left, names, expr),
                                       _walk(node.right, names, expr))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_walk(node.operand, names, expr))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in _FUNCS and not node.keywords):
        return _FUNCS[node.func.id](*[_walk(arg, names, expr) for arg in node.args])
    raise ValueError(f"算式中出现不支持的语法: {expr!r}")
