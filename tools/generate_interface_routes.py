import ast
import glob
import json
import os
import re
from collections import defaultdict
from itertools import product

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DYNAMIC = "⟪*⟫"
COMMON_ROOTS = {
    "adm_", "pub", "pa", "pr", "offer", "main_menu", "back_to_start",
    "private_channels", "public_channels", "subscription", "vip", "meth_",
    "gift_code", "phone_share", "support", "ticket", "conversation",
    "ref", "botban", "admin_botban", "reply_to_", "bcast",
    "individual_channels", "ich",
}


def simple_name_targets(node):
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        result = []
        for elt in node.elts:
            result.extend(simple_name_targets(elt))
        return result
    return []


class FunctionCollector(ast.NodeVisitor):
    def __init__(self, path, lines):
        self.path = path
        self.lines = lines
        self.functions = []
        self.routes = defaultdict(lambda: {"labels": [], "sources": []})
        self.indirect_literals = []

    def visit_FunctionDef(self, node):
        self.functions.append(node)
        self.generic_visit(node)
        self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def current_function(self):
        return self.functions[-1] if self.functions else None

    def assignment_env(self, fn):
        if fn is None:
            return {}
        env = defaultdict(list)

        class AssignVisitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                if node is fn:
                    self.generic_visit(node)
            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Lambda(self, node):
                return

            def visit_Assign(self, node):
                for target in node.targets:
                    for name in simple_name_targets(target):
                        env[name].append(node.value)
                self.generic_visit(node.value)

            def visit_AnnAssign(self, node):
                if node.value is not None:
                    for name in simple_name_targets(node.target):
                        env[name].append(node.value)
                    self.generic_visit(node.value)

            def visit_NamedExpr(self, node):
                for name in simple_name_targets(node.target):
                    env[name].append(node.value)
                self.generic_visit(node.value)

        AssignVisitor().visit(fn)
        return env

    def eval_expr(self, node, env, depth=0, seen=()):
        if depth > 7:
            return []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.JoinedStr):
            pieces = [""]
            for part in node.values:
                if isinstance(part, ast.Constant):
                    options = [str(part.value)]
                elif isinstance(part, ast.FormattedValue):
                    value = part.value
                    if isinstance(value, ast.Name) and value.id in env and value.id not in seen:
                        options = []
                        for assigned in env[value.id]:
                            options.extend(self.eval_expr(assigned, env, depth + 1, seen + (value.id,)))
                        options = [x for x in options if x]
                        if not options:
                            options = [DYNAMIC]
                    else:
                        options = [DYNAMIC]
                else:
                    options = [DYNAMIC]
                pieces = [left + right for left, right in product(pieces, options)]
            return pieces
        if isinstance(node, ast.Name):
            if node.id in env and node.id not in seen:
                result = []
                for assigned in env[node.id]:
                    result.extend(self.eval_expr(assigned, env, depth + 1, seen + (node.id,)))
                return result
            return []
        if isinstance(node, ast.IfExp):
            return self.eval_expr(node.body, env, depth + 1, seen) + self.eval_expr(node.orelse, env, depth + 1, seen)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.eval_expr(node.left, env, depth + 1, seen)
            right = self.eval_expr(node.right, env, depth + 1, seen)
            if left and right:
                return [a + b for a, b in product(left, right)]
        return []

    def label_value(self, node, env):
        options = self.eval_expr(node, env) if node is not None else []
        if not options and isinstance(node, ast.JoinedStr):
            options = []
            for part in node.values:
                options.append(str(part.value) if isinstance(part, ast.Constant) else "…")
            options = ["".join(options)]
        if not options and isinstance(node, ast.Constant) and isinstance(node.value, str):
            options = [node.value]
        return options[:4]

    @staticmethod
    def route_like(value):
        if not isinstance(value, str) or not value or len(value) > 180:
            return False
        if any(ch.isspace() for ch in value):
            return False
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*(?::[A-Za-z0-9_.*{}<>-]*)*", value):
            return False
        root = value.split(":", 1)[0]
        return root.startswith("adm_") or any(root.startswith(x) for x in COMMON_ROOTS if x != "adm_")

    def add_route(self, pattern, label, source):
        pattern = pattern.strip()
        if not pattern or pattern == DYNAMIC:
            return
        record = self.routes[pattern]
        if label and label not in record["labels"]:
            record["labels"].append(label)
        if source not in record["sources"]:
            record["sources"].append(source)

    def visit_Call(self, node):
        is_button = isinstance(node.func, ast.Name) and node.func.id == "InlineKeyboardButton"
        if not is_button:
            is_button = isinstance(node.func, ast.Attribute) and node.func.attr == "InlineKeyboardButton"
        if is_button:
            callback_node = next((kw.value for kw in node.keywords if kw.arg == "callback_data"), None)
            if callback_node is not None:
                fn = self.current_function()
                env = self.assignment_env(fn)
                labels_node = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "text"), None)
                labels = self.label_value(labels_node, env)
                source = {
                    "file": os.path.relpath(self.path, ROOT),
                    "line": node.lineno,
                    "function": fn.name if fn else "module",
                }
                for pattern in self.eval_expr(callback_node, env):
                    for label in labels or [""]:
                        self.add_route(pattern, label, source)
        self.generic_visit(node)

def build():
    all_routes = defaultdict(lambda: {"labels": [], "sources": []})
    for path in sorted(glob.glob(os.path.join(ROOT, "handlers", "*.py")) + [os.path.join(ROOT, "main.py")]):
        text = open(path, encoding="utf-8").read()
        tree = ast.parse(text, filename=path)
        collector = FunctionCollector(path, text.splitlines())
        collector.visit(tree)
        for pattern, record in collector.routes.items():
            for label in record["labels"]:
                if label not in all_routes[pattern]["labels"]:
                    all_routes[pattern]["labels"].append(label)
            for source in record["sources"]:
                if source not in all_routes[pattern]["sources"]:
                    all_routes[pattern]["sources"].append(source)
        # The admin section menu keeps button callbacks in a local action table
        # and passes them through a variable, so record those literal targets.
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "_admin_section_view"):
            for assignment in ast.walk(fn):
                if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
                    continue
                targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
                if not any(isinstance(target, ast.Name) and target.id == "sections" for target in targets):
                    continue
                value = assignment.value
                if not isinstance(value, ast.Dict):
                    continue
                button_line = next(
                    (
                        call.lineno for call in ast.walk(fn)
                        if isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == "InlineKeyboardButton"
                        and any(kw.arg == "callback_data" and isinstance(kw.value, ast.Name) and kw.value.id == "callback" for kw in call.keywords)
                    ),
                    assignment.lineno,
                )
                for section_value in value.values:
                    if not isinstance(section_value, ast.Tuple) or len(section_value.elts) < 3:
                        continue
                    actions = section_value.elts[2]
                    if not isinstance(actions, (ast.List, ast.Tuple)):
                        continue
                    for action in actions.elts:
                        if not isinstance(action, (ast.List, ast.Tuple)) or len(action.elts) < 2:
                            continue
                        label_node, callback_node = action.elts[:2]
                        if not (isinstance(callback_node, ast.Constant) and isinstance(callback_node.value, str)):
                            continue
                        label = label_node.value if isinstance(label_node, ast.Constant) and isinstance(label_node.value, str) else "إجراء من قسم الإدارة"
                        pattern = callback_node.value
                        source = {"file": os.path.relpath(path, ROOT), "line": button_line, "function": "_admin_section_view"}
                        if label not in all_routes[pattern]["labels"]:
                            all_routes[pattern]["labels"].append(label)
                        if source not in all_routes[pattern]["sources"]:
                            all_routes[pattern]["sources"].append(source)
    # Commands and plain-input screens are part of the same searchable index.
    command_screens = [
        ("/start", "بدء البوت والقائمة الرئيسية", "handlers/user.py", "cmd_start"),
        ("/help", "المساعدة", "handlers/user.py", "cmd_help"),
        ("/admin", "لوحة الإدارة", "handlers/admin.py", "cmd_admin"),
    ]
    routes = []
    for command, title, file, function in command_screens:
        routes.append({"pattern": command, "label": title, "title": title, "sources": [{"file": file, "line": 1, "function": function}], "kind": "command"})
    for pattern in sorted(all_routes):
        rec = all_routes[pattern]
        sources = sorted(rec["sources"], key=lambda x: (x["file"], x["line"], x["function"]))
        labels = rec["labels"]
        label = labels[0] if labels else pattern
        title = f"وجهة زر: {label}" if label else f"وجهة callback: {pattern}"
        routes.append({"pattern": pattern, "label": label, "labels": labels[:6], "title": title, "sources": sources, "kind": "callback"})
    # Every admin text state gets a fixed number, separate from its preceding button.
    states = [
        ("ban", "إدخال بحث الحظر"), ("broadcast_confirm", "تأكيد الإذاعة"),
        ("broadcast_normal", "إدخال نص الإذاعة العادية"),
        ("broadcast_temp_duration", "إدخال مدة الإذاعة المؤقتة"),
        ("broadcast_temp_message", "إدخال نص الإذاعة المؤقتة"),
        ("channel_ban", "إدخال حظر القنوات"), ("link_channel", "إدخال القناة المرتبطة"),
        ("maintenance_access_message", "إدخال رسالة السماح بالصيانة"),
        ("maintenance_inactive_message", "إدخال رسالة إعادة التنشيط"),
        ("maintenance_reply", "إدخال رد الصيانة"), ("monitored_search", "إدخال بحث الرسائل المراقبة"),
        ("payment_partial_amounts", "إدخال مبالغ الدفع الجزئي"),
        ("payment_rejection_reason", "إدخال سبب رفض الدفع"), ("payment_search", "إدخال بحث المدفوعات"),
        ("user_activity_search", "إدخال بحث نشاط المستخدم"),
    ]
    for state, title in states:
        routes.append({"pattern": f"@admin_action:{state}", "label": state, "title": title, "sources": [{"file": "handlers/user.py", "line": 1, "function": "handle_text"}], "kind": "admin_state", "state": state})
    # Publisher conversation states are numeric IDs in handlers/publisher.py.
    publisher_states = [
        (0, "ناشر المنشورات — القائمة"), (1, "ناشر المنشورات — انتظار القناة"),
        (2, "ناشر المنشورات — اختيار القناة"), (3, "ناشر المنشورات — خيارات المنشور"),
        (4, "ناشر المنشورات — إدخال النص"), (5, "ناشر المنشورات — إدخال الوسائط"),
        (6, "ناشر المنشورات — إدخال زر"), (7, "ناشر المنشورات — التفاعلات"),
        (8, "ناشر المنشورات — قائمة القوالب"), (9, "ناشر المنشورات — محرر القالب"),
        (10, "ناشر المنشورات — تفاعلات القالب"), (11, "ناشر المنشورات — رابط القالب"),
        (12, "ناشر المنشورات — رابط تعديل المنشور"), (13, "ناشر المنشورات — قائمة تعديل المنشور"),
        (14, "ناشر المنشورات — تفاعلات تعديل المنشور"), (15, "ناشر المنشورات — زر تعديل المنشور"),
        (16, "ناشر المنشورات — زر النسخ"), (17, "ناشر المنشورات — زر نسخ القالب"),
        (18, "ناشر المنشورات — رابط متابعين المنشور"), (19, "ناشر المنشورات — رابط الحضور"),
        (20, "ناشر المنشورات — النص اللاحق للقالب"),
    ]
    for state, title in publisher_states:
        routes.append({"pattern": f"@publisher_state:{state}", "label": str(state), "title": title, "sources": [{"file": "handlers/publisher.py", "line": 60, "function": "_publisher_message_dispatcher"}], "kind": "publisher_state", "state": state})
    previous_ids = {}
    index_path = os.path.join(ROOT, "interface_routes.json")
    if os.path.exists(index_path):
        try:
            with open(index_path, encoding="utf-8") as index_file:
                previous_routes = json.load(index_file)
            for previous_route in previous_routes:
                key = (
                    previous_route.get("kind"),
                    previous_route.get("pattern"),
                    previous_route.get("state"),
                )
                if isinstance(previous_route.get("id"), int):
                    previous_ids[key] = previous_route["id"]
        except (OSError, json.JSONDecodeError):
            previous_ids = {}

    used_ids = set(previous_ids.values())
    next_id = max(used_ids, default=0) + 1
    for route in routes:
        key = (route.get("kind"), route.get("pattern"), route.get("state"))
        existing_id = previous_ids.get(key)
        if existing_id is not None:
            route["id"] = existing_id
            continue
        while next_id in used_ids:
            next_id += 1
        route["id"] = next_id
        used_ids.add(next_id)
        next_id += 1
    routes_by_pattern = {route.get("pattern"): route for route in routes}
    home_route = routes_by_pattern.get("back_to_start")
    main_menu_route = routes_by_pattern.get("main_menu")
    if home_route and main_menu_route:
        home_id = home_route["id"]
        home_title = "وجهة زر: القائمة الرئيسية"
        for route in (home_route, main_menu_route):
            route["id"] = home_id
            route["title"] = home_title
            route["screen_group"] = "main_menu"
        main_menu_route["screen_alias_of"] = "back_to_start"
    return routes

routes = build()
with open(os.path.join(ROOT, "interface_routes.json"), "w", encoding="utf-8") as f:
    json.dump(routes, f, ensure_ascii=False, indent=2)
with open(os.path.join(ROOT, "INTERFACE_GUIDE.md"), "w", encoding="utf-8") as f:
    f.write("# دليل واجهات بوت MMM — فهرس كامل للانتقالات\n\n")
    f.write("كل رقم يعرّف وجهة واجهة أو انتقالًا يمكن الوصول إليه بزر، أو شاشة أمر/إدخال نص. عند الضغط على زر يظهر **رقم الوجهة** بخط عريض أعلى الشاشة، ثم يليه سطران فارغان. إذا تطابق callback لعدة أزرار لأنها تفتح الوجهة نفسها، فإنها تشترك في الرقم نفسه؛ صفحات العناصر الديناميكية يُعرض معها رقم الصفحة/المعرّف الموجود أصلًا في النص.\n\n")
    f.write("لإبلاغ مساعد ذكاء اصطناعي، أرسل الرقم الظاهر، وصف الزر الذي ضغطته، والنتيجة المتوقعة. المسار والـcallback في الجدول يحددان موضع التنفيذ بدقة.\n\n")
    f.write(f"عدد الوجهات المفهرسة: **{len(routes)}**.\n\n")
    f.write("| الرقم | اسم الوجهة / نص الزر | callback أو الحالة | المصدر والدالة |\n|---:|---|---|---|\n")
    for route in routes:
        sources = ", ".join(f"`{s['file']}:{s['line']}` `{s['function']}`" for s in route.get("sources", [])[:3])
        f.write(f"| {route['id']} | {route['title'].replace('|','\\|')} | `{route['pattern']}` | {sources} |\n")
    f.write("\n## صيانة الفهرس\n\n")
    f.write("- ملف التشغيل الآلي: `interface_guide.py`؛ بيانات المطابقة الثابتة: `interface_routes.json`؛ هذا الملف هو الدليل المقروء.\n")
    f.write("- عند إضافة زر جديد، أعد توليد/تحديث هذه الملفات، وتأكد أن callback_data الجديد له صف ورقم. يجوز مشاركة الرقم بين callbacks تعود إلى الشاشة نفسها فقط.\n")
    f.write("- المتغيرات مثل أرقام الصفحات ومعرّفات المستخدمين تُحوّل إلى نمط callback واحد، ويظل الرقم ثابتًا لنوع الوجهة مع بقاء قيم الصفحة أو المستخدم في نص الواجهة.\n")
print(f"routes={len(routes)} callback_patterns={sum(r['kind']=='callback' for r in routes)}")
print('patterns with weak wildcard:')
for r in routes:
 if r['kind']=='callback' and r['pattern']=='*': print(r)
