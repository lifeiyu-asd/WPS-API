"""WPS CLI Excel／智能表格客户端，适用于金山文档在线 .xlsx 和 .ksheet。"""

import json
import platform
import re
import secrets
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlsplit

import requests


DEFAULT_ENDPOINT = "https://mcp-center.wps.cn/skill_hub/api/v1/tool"
CLI_VERSION = "2.7.3"
_UNSET: Any = object()


class WPSSheetError(RuntimeError):
    # 保存接口错误码、HTTP 状态和附加信息
    def __init__(self, message: str, *, code: Any = None, status_code: Optional[int] = None, details: Any = None):
        """输入错误说明及可选错误信息，创建异常，不记录 Token。"""
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details


class WPSSheetClient:
    # 初始化文档分享链接和 Skill Token，工作表名称在每次调用时指定
    def __init__(self, url: str, token: str):
        """
        输入文档分享链接和 Skill Token，创建客户端，不立即发起请求。

        需要工作表的业务方法每次传入 sheet_name，可以操作同一文件内不同工作表。
        工作表名称为文件底部标签名，调用时读取工作表列表并精确匹配 ID。
        支持 .xlsx／.ksheet 在线文档；不是本地 Excel 文件读写，也不是 .dbt 多维表接口。
        网关、30 秒超时、客户端标识和连接池由内部管理，默认直连。
        """
        if not isinstance(token, str) or not token.strip():
            raise ValueError("请提供金山文档 Skill Token")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("url 必须是完整文档分享链接")
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("url 必须是有效的 HTTP/HTTPS 文档分享链接")
        self._token = token.strip()
        self.url = url.strip()
        self.endpoint = DEFAULT_ENDPOINT
        self.timeout = 30
        self._client_id = secrets.token_hex(8)
        self._session = requests.Session()
        self._session.trust_env = False

    # 生成通用 kdocs-cli 的认证和来源请求头
    def _get_headers(self) -> Dict[str, str]:
        """无输入，返回本地核对过的通用 CLI 请求头，每次生成新的运行 ID。"""
        system = {"Windows": "windows", "Darwin": "darwin", "Linux": "linux"}.get(platform.system(), "unknown")
        machine = platform.machine().lower()
        arch = {"amd64": "amd64", "x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
        return {
            "Authorization": "Bearer " + self._token,
            "Content-Type": "application/json",
            "User-Agent": f"kdocs-cli/{CLI_VERSION} ({system}/{arch})",
            "X-Cli-Version": CLI_VERSION,
            "X-Client-Id": self._client_id,
            "X-Client-Source": "unknown",
            "X-Request-Source": "unknown",
            "X-Run-Id": secrets.token_hex(8),
        }

    # 解析普通 JSON 或 SSE 事件流，正确解码中文
    def _decode_response(self, response: requests.Response) -> Any:
        """输入 HTTP 响应，返回 JSON 正文或 SSE result 事件中的实际网关结果。"""
        text = response.content.decode("utf-8-sig")
        if "text/event-stream" not in response.headers.get("Content-Type", "").lower() and not text.lstrip().startswith(("event:", "data:", ":")):
            return json.loads(text)
        events, kind, data_lines = [], "message", []
        for line in text.splitlines() + [""]:
            if not line:
                if data_lines:
                    events.append((kind, "\n".join(data_lines)))
                kind, data_lines = "message", []
                continue
            if line.startswith(":"):
                continue
            field, separator, value = line.partition(":")
            if not separator:
                continue
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                kind = value
            elif field == "data":
                data_lines.append(value)
        results = [data for event, data in events if event == "result"]
        if results:
            return json.loads(results[-1])
        for event, data in reversed(events):
            if event == "error":
                payload = json.loads(data)
                raise WPSSheetError(str(payload.get("message") or payload.get("msg") or "SSE 错误事件"), code=payload.get("code"), details=payload)
            if event == "message" and data.strip() != "[DONE]":
                try:
                    payload = json.loads(data)
                except ValueError:
                    continue
                if isinstance(payload, dict) and "code" in payload:
                    return payload
        raise ValueError("SSE 响应未包含最终 result 事件")

    # 发送一次工具网关请求，不自动重试写操作
    def _request(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """输入工具名和参数字典，返回完整网关响应；网络或网关错误抛出 WPSSheetError。"""
        body = {"tool": tool, "args": args}
        try:
            json.dumps(body, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("参数必须可编码为 JSON，不能含 NaN、无穷值或 Python 对象") from error
        try:
            response = self._session.post(self.endpoint, json=body, headers=self._get_headers(), timeout=self.timeout, allow_redirects=False)
        except requests.RequestException as error:
            raise WPSSheetError("网络请求失败，工具：" + tool, details={"tool": tool, "state_uncertain": True}) from error
        try:
            payload = self._decode_response(response)
        except (ValueError, UnicodeError) as error:
            raise WPSSheetError(
                f"接口响应解析失败，HTTP {response.status_code}，工具：{tool}", status_code=response.status_code,
                details={"content_type": response.headers.get("Content-Type"), "response_bytes": len(response.content), "state_uncertain": True},
            ) from error
        if not isinstance(payload, dict):
            raise WPSSheetError("接口响应不是 JSON 对象", status_code=response.status_code)
        if not 200 <= response.status_code < 300 or payload.get("code") is not None and str(payload["code"]) != "0":
            raise WPSSheetError(str(payload.get("message") or payload.get("msg") or "网关调用失败"), code=payload.get("code"), status_code=response.status_code, details=payload)
        return payload

    # 校验业务参数并调用对应的真实 CLI 工具
    def _call_function(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """输入已核对的工具名和参数，校验必填项、类型和条件必填项，再返回完整响应。"""
        definitions = {name: (kind, requirement) for name, kind, requirement in _PARAMETER_DEFINITIONS[tool]}
        unknown = set(args) - definitions.keys()
        if unknown:
            raise ValueError("未知参数：" + ", ".join(sorted(unknown)))
        alternatives = []
        for name, (kind, requirement) in definitions.items():
            if requirement == "required" and (name not in args or args[name] is None):
                raise ValueError("缺少必填参数：" + name)
            if requirement == "one-of":
                alternatives.append(name)
            if name not in args or args[name] is None:
                continue
            value = args[name]
            valid = {
                "string": lambda: isinstance(value, str),
                "integer": lambda: isinstance(value, int) and not isinstance(value, bool),
                "boolean": lambda: isinstance(value, bool),
                "object": lambda: isinstance(value, dict),
                "array[object]": lambda: isinstance(value, list) and all(isinstance(item, dict) for item in value),
                "array[string]": lambda: isinstance(value, list) and all(isinstance(item, str) for item in value),
                "array[integer]": lambda: isinstance(value, list) and all(isinstance(item, int) and not isinstance(item, bool) for item in value),
            }[kind]()
            if not valid:
                raise ValueError(name + " 类型必须为 " + kind)
        if alternatives and sum(name in args and args[name] not in (None, "") for name in alternatives) != 1:
            raise ValueError("以下参数必须且只能提供一个：" + ", ".join(alternatives))
        return self._request(tool, args)

    # 从初始化配置取得文档定位参数
    def _document_args(self) -> Dict[str, Any]:
        """无输入，返回初始化时指定的文档分享链接，不发起请求。"""
        return {"url": self.url}

    # 为仅接受文件 ID 的图片接口解析分享链接
    def _resolve_file_id(self) -> str:
        """无输入，通过只读文件信息接口解析当前分享链接，返回真实文件 ID。"""
        try:
            payload = self._request("get_file_info", self._document_args())
        except WPSSheetError as error:
            raise WPSSheetError("解析文件 ID 失败，目标操作尚未发送：" + str(error), code=error.code, status_code=error.status_code,
                                details={"stage": "resolve_file_id", "target_operation_sent": False, "state_uncertain": False}) from error
        data = payload.get("data")
        value = data.get("id") if isinstance(data, dict) else None
        if not isinstance(value, str) or not value:
            raise WPSSheetError("文件信息中未返回有效 ID，目标操作尚未发送")
        return value

    # 按工作表名称精确匹配 ID，找不到或重名时终止后续操作
    def _resolve_sheet(self, sheet_name: str) -> Dict[str, Any]:
        """输入本次工作表名称，查询 get_sheets_info，返回唯一匹配的元信息。"""
        if not isinstance(sheet_name, str) or not sheet_name.strip():
            raise ValueError("本次调用必须传入非空 sheet_name 工作表名称")
        try:
            payload = self._call_function("sheet.get_sheets_info", self._document_args())
        except WPSSheetError as error:
            raise WPSSheetError("查询工作表失败，目标操作尚未发送：" + str(error), code=error.code, status_code=error.status_code,
                                details={"stage": "resolve_sheet", "target_operation_sent": False, "state_uncertain": False}) from error
        container = payload
        sheets = None
        for _ in range(5):
            if not isinstance(container, dict):
                break
            if isinstance(container.get("sheetsInfo"), list):
                sheets = container["sheetsInfo"]
                break
            container = container.get("detail") if isinstance(container.get("detail"), dict) else container.get("data")
        if sheets is None:
            raise WPSSheetError("工作表列表响应缺少 sheetsInfo，目标操作尚未发送")
        matches = [sheet for sheet in sheets if isinstance(sheet, dict) and sheet.get("sheetName") == sheet_name]
        if len(matches) != 1:
            raise WPSSheetError("工作表不存在或名称重复，目标操作尚未发送")
        sheet = matches[0]
        if not isinstance(sheet.get("sheetId"), int) or isinstance(sheet["sheetId"], bool):
            raise WPSSheetError("工作表 ID 无效，目标操作尚未发送")
        return sheet

    # 自动补齐文档和工作表配置后调用接口
    def _invoke(self, tool: str, values: Dict[str, Any]) -> Dict[str, Any]:
        """输入业务参数，使用固定文档和本次工作表名称，返回完整网关结果。"""
        args = {name: value for name, value in values.items() if value is not _UNSET}
        sheet_name = args.pop("sheet_name", None)
        if tool in ("sheet.get_attachment_url", "sheet.create_float_images"):
            # 这两个接口的 url 是资源地址，不能用文档分享链接覆盖。
            args["file_id"] = self._resolve_file_id()
        else:
            args.update(self._document_args())
        names = {name for name, _, _ in _PARAMETER_DEFINITIONS[tool]}
        if "worksheet_id" in names:
            # 即使服务端允许省略，也明确定位工作表，避免误写第一张表。
            sheet_id = self._resolve_sheet(sheet_name)["sheetId"]
            args["worksheet_id"] = sheet_id
            if "sheet_id" in names:
                args["sheet_id"] = sheet_id
        if tool == "sheet.delete_sheets":
            args["worksheet_ids"] = [self._resolve_sheet(sheet_name)["sheetId"]]
        return self._call_function(tool, args)

    # 将 A1 区域或原生坐标转换成零基坐标
    def _range(self, value: Union[str, Dict[str, int]], *, camel_case: bool = False) -> Dict[str, int]:
        """
        输入 A1:C10 或原生坐标对象，返回包含起止行列的字典，起止均包含。

        A1 字符串按用户习惯从 1 开始；原生坐标对象必须从 0 开始。
        不接受整列 A:A、整行 1:1 或跨工作表区域，避免无意操作超大范围。
        """
        keys = ("row_from", "row_to", "col_from", "col_to")
        camel = ("rowFrom", "rowTo", "colFrom", "colTo")
        if isinstance(value, str):
            match = re.fullmatch(r"\$?([A-Za-z]+)\$?([1-9][0-9]*)(?::\$?([A-Za-z]+)\$?([1-9][0-9]*))?", value.strip())
            if not match:
                raise ValueError("区域格式应为 A1 或 A1:C10")
            # 将列字母转换成零基列索引
            def column(letters: str) -> int:
                """输入列字母，返回零基列索引。"""
                result = 0
                for letter in letters.upper():
                    result = result * 26 + ord(letter) - ord("A") + 1
                return result - 1
            coordinates = [int(match[2]) - 1, int(match[4] or match[2]) - 1, column(match[1]), column(match[3] or match[1])]
        elif isinstance(value, dict):
            selected_keys = keys if set(value) == set(keys) else camel if set(value) == set(camel) else None
            if selected_keys is None:
                raise ValueError("区域对象必须完整包含起止行列四个坐标，不能包含其他参数")
            coordinates = [value[key] for key in selected_keys]
        else:
            raise ValueError("区域必须是 A1 字符串或坐标字典")
        if any(not isinstance(item, int) or isinstance(item, bool) or item < 0 for item in coordinates):
            raise ValueError("区域坐标必须是非负整数")
        row_from, row_to, col_from, col_to = coordinates
        if row_from > row_to or col_from > col_to or row_to > 1048575 or col_to > 16383:
            raise ValueError("区域起止顺序错误或超过 Excel 行列范围")
        return dict(zip(camel if camel_case else keys, coordinates))

    # 规范化二维写入数据，保留空值、零值和布尔值
    def _values(self, values: List[List[Any]]) -> List[List[str]]:
        """输入非空等宽二维列表，转成 CLI formula 写入值；以 = 开头的字符串作为公式。"""
        if not isinstance(values, list) or not values or not all(isinstance(row, list) and row for row in values):
            raise ValueError("values 必须是非空二维列表")
        if any(len(row) != len(values[0]) for row in values):
            raise ValueError("二维列表每一行的列数必须相同")
        result = []
        for row in values:
            converted = []
            for value in row:
                if value is None:
                    converted.append("")
                elif isinstance(value, bool):
                    converted.append("TRUE" if value else "FALSE")
                elif isinstance(value, (str, int, float)):
                    json.dumps(value, allow_nan=False)
                    converted.append(str(value))
                else:
                    raise ValueError("单元格值只支持字符串、数字、布尔值或 None")
            result.append(converted)
        return result

    # 从指定单元格批量写入二维数据，可用于新增或修改
    def write_data(self, values: List[List[Any]], start_cell: str = "A1", *, sheet_name: str) -> Dict[str, Any]:
        """输入二维数据和起始单元格，生成每个单元格的写入操作，一次请求完成；会覆盖原值。"""
        rows = self._values(values)
        start = self._range(start_cell)
        if start["row_from"] != start["row_to"] or start["col_from"] != start["col_to"]:
            raise ValueError("start_cell 必须是单个单元格")
        if start["row_from"] + len(rows) > 1048576 or start["col_from"] + len(rows[0]) > 16384:
            raise ValueError("写入区域超过 Excel 行列范围")
        operations = []
        for row_index, row in enumerate(rows, start["row_from"]):
            for column_index, value in enumerate(row, start["col_from"]):
                operations.append({"opType": "formula", "rowFrom": row_index, "rowTo": row_index,
                                   "colFrom": column_index, "colTo": column_index, "formula": value})
        return self._invoke("sheet.update_range_data", {
            "sheet_name": sheet_name,
            "rangeData": operations,
        })

    # 在已使用区域末尾追加多行数据
    def add_rows(self, values: List[List[Any]], *, sheet_name: str) -> Dict[str, Any]:
        """
        输入二维数据和工作表名称，按顺序追加多行，返回每行结果及已确认完成的行数。

        每行一次请求，整个调用不是事务。失败时停止，异常 details 给出 completed_rows；不要盲目重试整批。
        """
        rows = self._values(values)
        sheet_id = self._resolve_sheet(sheet_name)["sheetId"]
        results = []
        for row in rows:
            args = self._document_args()
            args.update({"worksheet_id": sheet_id, "range_data": [
                {"op_type": "cell_operation_type_formula", "col": index, "formula": value} for index, value in enumerate(row)
            ]})
            try:
                payload = self._call_function("sheet.add_row", args)
                data = payload.get("data")
                if isinstance(data, dict) and data.get("result") not in (None, "ok"):
                    raise WPSSheetError("追加行工具返回失败", details=payload)
                results.append(payload)
            except WPSSheetError as error:
                details = dict(error.details) if isinstance(error.details, dict) else {}
                details.update({"completed_rows": len(results), "failed_row": len(results) + 1, "previous_results": results})
                raise WPSSheetError("追加多行中途失败：" + str(error), code=error.code, status_code=error.status_code, details=details) from error
        return {"success": True, "count": len(results), "results": results}

    # 从指定位置插入空白行
    def insert_rows(self, start_row: int, count: int = 1, *, sheet_name: str) -> Dict[str, Any]:
        """输入从 1 开始的行号及数量，在该行之前插入空行，返回完整网关结果。"""
        if isinstance(start_row, bool) or not isinstance(start_row, int) or isinstance(count, bool) or not isinstance(count, int) or start_row < 1 or count < 1 or start_row + count - 1 > 1048576:
            raise ValueError("start_row 和 count 必须为正整数且不超过 Excel 行范围")
        return self._invoke("sheet.insert_rows_cols", {
            "sheet_name": sheet_name,
            "type": "row", "row_from": start_row - 1, "row_to": start_row + count - 2,
        })

    # 删除整行并将下方记录上移
    def delete_rows(self, start_row: int, count: int = 1, *, sheet_name: str) -> Dict[str, Any]:
        """输入工作表名称、从 1 开始的行号及数量，删除该表整行，不是仅清空单元格。"""
        if isinstance(start_row, bool) or not isinstance(start_row, int) or isinstance(count, bool) or not isinstance(count, int) or start_row < 1 or count < 1:
            raise ValueError("start_row 和 count 必须是正整数")
        sheet = self._resolve_sheet(sheet_name)
        max_col, max_row = sheet.get("maxCol"), sheet.get("maxRow")
        if not isinstance(max_col, int) or not isinstance(max_row, int) or start_row + count - 2 > max_row:
            raise ValueError("工作表行列边界无效或删除行超过表格范围")
        args = self._document_args()
        args.update({"worksheet_id": sheet["sheetId"], "shift_type": "shift_up", "range_data": [
            {"row_from": start_row - 1, "row_to": start_row + count - 2, "col_from": 0, "col_to": max_col}
        ]})
        return self._call_function("sheet.delete_range_data", args)

    # 直接调用完整工具名，保留原始 CLI 协议入口
    def call(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """输入工具名和完整原始参数，直接调用，不自动填入文档或工作表。"""
        if not isinstance(tool, str) or not tool or not isinstance(args, dict):
            raise ValueError("tool 必须是非空字符串，args 必须是字典")
        return self._request(tool, args)

    # 关闭本客户端创建的连接池
    def close(self) -> None:
        """无输入，关闭本客户端创建的 Session。"""
        self._session.close()

    # 进入 with 上下文
    def __enter__(self) -> "WPSSheetClient":
        """无输入，返回客户端本身。"""
        return self

    # 退出 with 上下文并释放连接
    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        """输入上下文异常信息，关闭连接，不吞掉异常。"""
        self.close()

    # 获取指定表格文件的所有工作表信息，包含每个工作表的名称、索引、数据区域范围等
    def get_sheets_info(
        self,
    ) -> Dict[str, Any]:
        """
        获取指定表格文件的所有工作表信息，包含每个工作表的名称、索引、数据区域范围等。

        文档使用初始化的 url；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.get_sheets_info
        """
        return self._invoke('sheet.get_sheets_info', {})


    # 在指定表格文件中新增工作表。可指定名称、数量、插入位置和默认列宽
    def add_sheet(
        self,
        *,
        before: Dict[str, Any] = _UNSET,
        after: Dict[str, Any] = _UNSET,
        end: bool = _UNSET,
        defColWidth: int = _UNSET,
        count: int = _UNSET,
        name: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        在指定表格文件中新增工作表。可指定名称、数量、插入位置和默认列宽。

        文档使用初始化的 url；返回完整网关结果，不自动重试或翻页。
        before（object/optional）：插入到指定工作表之前；与 `after`、`end` 三选一
        after（object/optional）：插入到指定工作表之后；与 `before`、`end` 三选一
        end（boolean/optional）：是否插入到末尾；与 `before`、`after` 三选一
        defColWidth（integer/optional）：默认列宽，如 `1335`（约 10.5 个字符）
        count（integer/optional）：新增工作表数量，默认 `1` (default: 1)
        name（string/optional）：工作表名，默认 `sheetn`
        API Command：sheet.add_sheet
        """
        return self._invoke('sheet.add_sheet', {
            'before': before,
            'after': after,
            'end': end,
            'defColWidth': defColWidth,
            'count': count,
            'name': name,
        })


    # 读取指定 A1 区域中的单元格数据
    def get_range_data(
        self,
        *,
        sheet_name: str,
        range: Union[str, Dict[str, int]],
    ) -> Dict[str, Any]:
        """
        读取指定 A1 区域中的单元格数据。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（object/required）：选区范围（必须为对象，即使只读取一个单元格也必须包裹在对象中传入，不可传数组），行列索引均为 0-based
        range 也可传 A1:C10 字符串，自动转成 CLI 需要的零基坐标对象。
        API Command：sheet.get_range_data
        """
        return self._invoke('sheet.get_range_data', {
            "sheet_name": sheet_name,
            'range': self._range(range, camel_case=True),
        })


    # 批量写入单元格操作（CLI 下划线命名协议，含格式和图片）
    def range_data_batch_update(
        self,
        *,
        sheet_name: str,
        range_data: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        批量写入单元格操作（CLI 下划线命名协议，含格式和图片）。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range_data（array[object]/required）：单元格操作数组
        API Command：sheet.range_data_batch_update
        """
        return self._invoke('sheet.range_data_batch_update', {
            "sheet_name": sheet_name,
            'range_data': range_data,
        })


    # 更新指定工作表，支持重命名以及调整工作表位置。适用于 Excel（.xlsx）和智能表格（.ksheet）
    def update_sheet(
        self,
        *,
        sheet_name: str,
        move_sheet_id: int = _UNSET,
        move_type: str = _UNSET,
        name: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        更新指定工作表，支持重命名以及调整工作表位置。适用于 Excel（.xlsx）和智能表格（.ksheet）。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        move_sheet_id（integer/optional）：移动时参照的工作表 ID
        move_type（string/optional）：需要移动的位置，若不传则不移动位置 [sheet_move_type_before|sheet_move_type_after]
        name（string/optional）：工作表名
        API Command：sheet.update_sheet
        """
        return self._invoke('sheet.update_sheet', {
            "sheet_name": sheet_name,
            'move_sheet_id': move_sheet_id,
            'move_type': move_type,
            'name': name,
        })


    # 删除本次指定名称的工作表
    def delete_sheets(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        删除 sheet_name 指定的工作表；底层使用批量删除接口，封装按名称定位单张表。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.delete_sheets
        """
        return self._invoke('sheet.delete_sheets', {
            "sheet_name": sheet_name,
        })


    # 删除指定区域的行或列，删除后将其余内容上移或左移。适用于 Excel（.xlsx）和智能表格（.ksheet）
    def delete_range_data(
        self,
        *,
        sheet_name: str,
        range_data: List[Dict[str, Any]],
        shift_type: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        删除指定区域的行或列，删除后将其余内容上移或左移。适用于 Excel（.xlsx）和智能表格（.ksheet）。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range_data（array[object]/required）：范围数组；调用方需保证参数在行列最大最小值范围内，超过则执行失败。最大值可通过 `sheet.get_sheets_info` 获取
        shift_type（string/optional）：移动方式，默认向上移动 [shift_up|shift_left] (default: shift_up)
        API Command：sheet.delete_range_data
        """
        return self._invoke('sheet.delete_range_data', {
            "sheet_name": sheet_name,
            'range_data': range_data,
            'shift_type': shift_type,
        })


    # 在工作表已使用区域末尾追加一行数据，支持写入文本/公式和图片
    def add_row(
        self,
        *,
        sheet_name: str,
        range_data: List[Dict[str, Any]] = _UNSET,
    ) -> Dict[str, Any]:
        """
        在工作表已使用区域末尾追加一行数据，支持写入文本/公式和图片。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range_data（array[object]/optional）：新行各列的数据，按列顺序追加至已使用区域末尾，不可为空数组。
        API Command：sheet.add_row
        """
        return self._invoke('sheet.add_row', {
            "sheet_name": sheet_name,
            'range_data': range_data,
        })


    # 按条件筛选或搜索记录，支持 A1 区域和分页
    def query_records(
        self,
        range: Union[str, Dict[str, int]],
        filters: Optional[Dict[str, Any]] = None,
        page: int = 1,
        limit: int = 100,
        *,
        sheet_name: str,
        ignore_hidden_cell: bool = False,
        option_cols: List[int] = _UNSET,
        show_total: bool = True,
    ) -> Dict[str, Any]:
        """
        输入 A1 区域、筛选字典、页码和每页条数，返回网关原始响应，不自动翻页。

        sheet_name：本次操作的工作表名称，必填。

        page 从 1 开始；filters 使用 sheet 工具协议，例如 {"search":[{"col":0,"value":["张三"]}]}。
        col 是相对于查询区域的零基列索引；不是多维表的 mode/criteria 筛选协议。
        """
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            raise ValueError("page 必须是从 1 开始的整数")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("limit 必须是 1 至 1000 的整数")
        return self._invoke("sheet.find_range_data", {
            "sheet_name": sheet_name,
            "range": self._range(range), "page": {"page": page, "page_size": limit},
            "filter": filters if filters is not None else _UNSET, "ignore_hidden_cell": ignore_hidden_cell,
            "option_cols": option_cols, "show_total": show_total,
        })


    # 上传附件到文件，返回上传结果与对象标识（`object_id`）
    def get_attachment_url(
        self,
        *,
        filename: str,
        attachment_url: str = _UNSET,
        content_base64: str = _UNSET,
        source_type: str = _UNSET,
        source: str = _UNSET,
        cover_id: str = _UNSET,
        scale: int = _UNSET,
        map_id: str = _UNSET,
        content_type: str = "multipart/form-data",
    ) -> Dict[str, Any]:
        """
        上传附件到文件，返回上传结果与对象标识（`object_id`）。

        文档使用初始化的 url；返回完整网关结果，不自动重试或翻页。
        filename（string/required）：附件名
        attachment_url（string/one-of）：待上传附件的远程 URL，与 content_base64 二选一；不是文档分享链接。
        content_base64（string/one-of）：文件内容的 Base64 编码；与 `url` 二选一
        source_type（string/optional）：上传内容类型 [local_cover|user_cover] (default: file)
        source（string/optional）：来源，例如 `processon`
        cover_id（string/optional）：封面 ID；当 `source_type=local_cover` 时必填
        scale（integer/optional）：缩略图压缩比；当 `source_type=user_cover` 时必填
        map_id（string/optional）：占位图标志位（mapId）
        content_type（string/optional）：默认 multipart/form-data，对应 CLI 的 Content-Type 参数。
        API Command：sheet.get_attachment_url
        """
        return self._invoke('sheet.get_attachment_url', {
            'filename': filename,
            'url': attachment_url,
            'content_base64': content_base64,
            'source_type': source_type,
            'source': source,
            'cover_id': cover_id,
            'scale': scale,
            'map_id': map_id,
            'Content-Type': content_type,
        })


    # 获取指定工作表的区域权限列表。该能力面向智能表格（.ksheet），适合在新增、修改或删除区域权限前先读取现有配置
    def list_protection_ranges(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        获取指定工作表的区域权限列表。该能力面向智能表格（.ksheet），适合在新增、修改或删除区域权限前先读取现有配置。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.list_protection_ranges
        """
        return self._invoke('sheet.list_protection_ranges', {
            "sheet_name": sheet_name,})


    # 创建智能表格的区域权限配置
    def create_protection_ranges(
        self,
        *,
        sheets_protection_infos: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        创建智能表格的区域权限配置。

        文档使用初始化的 url；返回完整网关结果，不自动重试或翻页。
        sheets_protection_infos（array[object]/required）：工作表区域权限详细信息列表
        API Command：sheet.create_protection_ranges
        """
        return self._invoke('sheet.create_protection_ranges', {
            'sheets_protection_infos': sheets_protection_infos,
        })


    # 批量更新智能表格的区域权限配置
    def update_protection_ranges(
        self,
        *,
        sheets_protection_infos: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        批量更新智能表格的区域权限配置。

        文档使用初始化的 url；返回完整网关结果，不自动重试或翻页。
        sheets_protection_infos（array[object]/required）：区域权限更新配置列表
        API Command：sheet.update_protection_ranges
        """
        return self._invoke('sheet.update_protection_ranges', {
            'sheets_protection_infos': sheets_protection_infos,
        })


    # 批量删除智能表格中的区域权限配置
    def delete_protection_ranges(
        self,
        *,
        sheets_protection_infos: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        批量删除智能表格中的区域权限配置。

        文档使用初始化的 url；返回完整网关结果，不自动重试或翻页。
        sheets_protection_infos（array[object]/required）：待删除的区域权限配置列表
        API Command：sheet.delete_protection_ranges
        """
        return self._invoke('sheet.delete_protection_ranges', {
            'sheets_protection_infos': sheets_protection_infos,
        })


    # 获取指定区域内的数据校验规则。适用于读取下拉选项、输入限制或其他校验规则配置
    def get_data_validations(
        self,
        *,
        sheet_name: str,
        col_from: int,
        col_to: int,
        row_from: int,
        row_to: int,
    ) -> Dict[str, Any]:
        """
        获取指定区域内的数据校验规则。适用于读取下拉选项、输入限制或其他校验规则配置。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        col_from（integer/required）：起始列索引
        col_to（integer/required）：结束列索引
        row_from（integer/required）：起始行索引
        row_to（integer/required）：结束行索引
        API Command：sheet.get_data_validations
        """
        return self._invoke('sheet.get_data_validations', {
            "sheet_name": sheet_name,
            'col_from': col_from,
            'col_to': col_to,
            'row_from': row_from,
            'row_to': row_to,
        })


    # 为指定区域创建数据校验规则。常见用途包括创建下拉选项、限制输入范围或设置单元格输入约束
    def create_data_validations(
        self,
        *,
        sheet_name: str,
        args: Dict[str, Any],
        field_type: str,
        range: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        为指定区域创建数据校验规则。常见用途包括创建下拉选项、限制输入范围或设置单元格输入约束。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        args（object/required）：数据校验参数
        field_type（string/required）：字段类型，ET 目前仅支持 `List`（下拉列表）
        range（object/required）：区域范围（如需设置整列，`row_to` 传最大值 `1048575`）
        API Command：sheet.create_data_validations
        """
        return self._invoke('sheet.create_data_validations', {
            "sheet_name": sheet_name,
            'args': args,
            'field_type': field_type,
            'range': range,
        })


    # 更新指定区域的数据校验规则。适用于调整下拉候选项、校验条件或生效范围
    def update_data_validations(
        self,
        *,
        sheet_name: str,
        args: Dict[str, Any],
        field_type: str,
        range: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新指定区域的数据校验规则。适用于调整下拉候选项、校验条件或生效范围。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        args（object/required）：数据校验参数
        field_type（string/required）：字段类型，ET 目前仅支持 `List`（下拉列表）
        range（object/required）：区域范围（如需设置整列，`row_to` 传最大值 `1048575`）
        API Command：sheet.update_data_validations
        """
        return self._invoke('sheet.update_data_validations', {
            "sheet_name": sheet_name,
            'args': args,
            'field_type': field_type,
            'range': range,
        })


    # 删除指定区域内的数据校验规则。删除后，该区域将不再保留下拉限制或输入校验约束
    def delete_data_validations(
        self,
        *,
        sheet_name: str,
        range: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        删除指定区域内的数据校验规则。删除后，该区域将不再保留下拉限制或输入校验约束。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（object/required）：目标区域范围
        API Command：sheet.delete_data_validations
        """
        return self._invoke('sheet.delete_data_validations', {
            "sheet_name": sheet_name,
            'range': range,
        })


    # 获取工作表上的条件格式规则列表。适用于在新增、调整或清除条件格式前先查看当前配置
    def get_conditional_format_rules(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        获取工作表上的条件格式规则列表。适用于在新增、调整或清除条件格式前先查看当前配置。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.get_conditional_format_rules
        """
        return self._invoke('sheet.get_conditional_format_rules', {
            "sheet_name": sheet_name,})


    # 为工作表创建条件格式规则。适用于按单元格值、公式或其他条件自动高亮显示数据
    def create_conditional_format_rules(
        self,
        *,
        sheet_name: str,
        rule: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        为工作表创建条件格式规则。适用于按单元格值、公式或其他条件自动高亮显示数据。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        rule（object/required）：条件格式规则对象
        API Command：sheet.create_conditional_format_rules
        """
        return self._invoke('sheet.create_conditional_format_rules', {
            "sheet_name": sheet_name,
            'rule': rule,
        })


    # 更新现有条件格式规则。适用于调整判断条件、作用区域或命中后的显示样式
    def update_conditional_format_rules(
        self,
        *,
        sheet_name: str,
        rule: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新现有条件格式规则。适用于调整判断条件、作用区域或命中后的显示样式。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        rule（object/required）：条件格式规则对象
        API Command：sheet.update_conditional_format_rules
        """
        return self._invoke('sheet.update_conditional_format_rules', {
            "sheet_name": sheet_name,
            'rule': rule,
        })


    # 删除指定区域上的条件格式规则。适用于清理已有高亮、色阶或其他自动格式规则
    def delete_conditional_format_rules(
        self,
        *,
        sheet_name: str,
        ranges: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        删除指定区域上的条件格式规则。适用于清理已有高亮、色阶或其他自动格式规则。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        ranges（array[object]/required）：待清除条件格式的区域列表
        API Command：sheet.delete_conditional_format_rules
        """
        return self._invoke('sheet.delete_conditional_format_rules', {
            "sheet_name": sheet_name,
            'ranges': ranges,
        })


    # 查询工作表中的浮动图片列表
    def list_float_images(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        查询工作表中的浮动图片列表。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.list_float_images
        """
        return self._invoke('sheet.list_float_images', {
            "sheet_name": sheet_name,})


    # 获取指定浮动图片的详情。适用于在修改图片位置、尺寸或来源前读取当前信息
    def get_float_image(
        self,
        *,
        sheet_name: str,
        float_image_id: int,
    ) -> Dict[str, Any]:
        """
        获取指定浮动图片的详情。适用于在修改图片位置、尺寸或来源前读取当前信息。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        float_image_id（integer/required）：浮动图片 ID
        API Command：sheet.get_float_image
        """
        return self._invoke('sheet.get_float_image', {
            "sheet_name": sheet_name,
            'float_image_id': float_image_id,
        })


    # 在工作表中创建浮动图片。支持通过附件、上传文件或外链 URL 的方式插入图片，并指定初始位置与尺寸
    def create_float_images(
        self,
        *,
        sheet_name: str,
        tag: str,
        x_pos: int,
        y_pos: int,
        attachment_id: str = _UNSET,
        upload_id: str = _UNSET,
        image_url: str = _UNSET,
        width: int = _UNSET,
        height: int = _UNSET,
        frontend_lt: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        在工作表中创建浮动图片。支持通过附件、上传文件或外链 URL 的方式插入图片，并指定初始位置与尺寸。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        tag（string/required）：图片类型，如 `sheet_pic_type_attachment` / `sheet_pic_type_url`
        x_pos（integer/required）：X 坐标（像素）
        y_pos（integer/required）：Y 坐标（像素）
        attachment_id（string/optional）：附件图片 ID
        upload_id（string/optional）：本地上传图片 ID
        image_url（string/optional）：远程图片 URL，对应原生 url；不是文档分享链接。
        width（integer/optional）：图片宽度
        height（integer/optional）：图片高度
        frontend_lt（object/optional）：基于行列的左上角定位对象
        API Command：sheet.create_float_images
        """
        return self._invoke('sheet.create_float_images', {
            "sheet_name": sheet_name,
            'tag': tag,
            'x_pos': x_pos,
            'y_pos': y_pos,
            'attachment_id': attachment_id,
            'upload_id': upload_id,
            'url': image_url,
            'width': width,
            'height': height,
            'frontend_lt': frontend_lt,
        })


    # 修改浮动图片的位置或尺寸。支持按像素坐标调整，也支持通过前端行列锚点重新定位
    def update_float_images(
        self,
        *,
        sheet_name: str,
        float_image_id: int,
        left: int = _UNSET,
        right: int = _UNSET,
        top: int = _UNSET,
        bottom: int = _UNSET,
        x_pos: int = _UNSET,
        y_pos: int = _UNSET,
        width: int = _UNSET,
        height: int = _UNSET,
        frontend_lt: Dict[str, Any] = _UNSET,
        frontend_rb: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        修改浮动图片的位置或尺寸。支持按像素坐标调整，也支持通过前端行列锚点重新定位。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        float_image_id（integer/required）：浮动图片 ID
        left（integer/optional）：矩形左边界 X 坐标
        right（integer/optional）：矩形右边界 X 坐标
        top（integer/optional）：矩形上边界 Y 坐标
        bottom（integer/optional）：矩形下边界 Y 坐标
        x_pos（integer/optional）：左上角 X 坐标
        y_pos（integer/optional）：左上角 Y 坐标
        width（integer/optional）：新宽度
        height（integer/optional）：新高度
        frontend_lt（object/optional）：左上角行列定位对象
        frontend_rb（object/optional）：右下角行列定位对象
        API Command：sheet.update_float_images
        """
        return self._invoke('sheet.update_float_images', {
            "sheet_name": sheet_name,
            'float_image_id': float_image_id,
            'left': left,
            'right': right,
            'top': top,
            'bottom': bottom,
            'x_pos': x_pos,
            'y_pos': y_pos,
            'width': width,
            'height': height,
            'frontend_lt': frontend_lt,
            'frontend_rb': frontend_rb,
        })


    # 删除指定的浮动图片。适用于清理工作表中的装饰图、附件图或误插入的图片
    def delete_float_images(
        self,
        *,
        sheet_name: str,
        float_image_id: int,
    ) -> Dict[str, Any]:
        """
        删除指定的浮动图片。适用于清理工作表中的装饰图、附件图或误插入的图片。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        float_image_id（integer/required）：浮动图片 ID
        API Command：sheet.delete_float_images
        """
        return self._invoke('sheet.delete_float_images', {
            "sheet_name": sheet_name,
            'float_image_id': float_image_id,
        })


    # 获取工作表当前的筛选配置。工作表必须已开启筛选（表中存在筛选）；未开启时请先调用 `sheet.open_filters`。适用于在更新筛选条件前先读取现有范围和筛选列规则
    def get_filters(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        获取工作表当前的筛选配置。工作表必须已开启筛选（表中存在筛选）；未开启时请先调用 `sheet.open_filters`。适用于在更新筛选条件前先读取现有范围和筛选列规则。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.get_filters
        """
        return self._invoke('sheet.get_filters', {
            "sheet_name": sheet_name,})


    # 为指定工作表开启筛选功能，并设置筛选范围。适用于把某块数据区域转成可按列筛选的表格区域；行列索引均为 0-based
    def open_filters(
        self,
        *,
        sheet_name: str,
        expand_filter_range: bool,
        range: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        为指定工作表开启筛选功能，并设置筛选范围。适用于把某块数据区域转成可按列筛选的表格区域；行列索引均为 0-based。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        expand_filter_range（boolean/required）：是否开启将空行后面的数据纳入筛选；仅当选区为单个单元格时生效
        range（object/required）：矩形筛选区域。若选区为单个单元格，将开启所有列的筛选。
        range（object/required）：若要修改筛选范围，请先关闭筛选后再调用本接口重新开启。
        API Command：sheet.open_filters
        """
        return self._invoke('sheet.open_filters', {
            "sheet_name": sheet_name,
            'expand_filter_range': expand_filter_range,
            'range': range,
        })


    # 更新工作表某一列的筛选条件
    def update_filters(
        self,
        *,
        sheet_name: str,
        col: int,
        condition: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新工作表某一列的筛选条件。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        col（integer/required）：要筛选的列号索引，从 0 开始
        condition（object/required）：筛选条件。可包含 `operator`、`param1`、`param2`。
        condition（object/required）：若 `param1` 与 `param2` 均未传入，则清空该列筛选。
        API Command：sheet.update_filters
        """
        return self._invoke('sheet.update_filters', {
            "sheet_name": sheet_name,
            'col': col,
            'condition': condition,
        })


    # 删除工作表当前的筛选配置。工作表必须已开启筛选（表中存在筛选）；若无筛选可删则无需调用本接口。删除后将移除整个筛选状态和筛选范围
    def delete_filters(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        删除工作表当前的筛选配置。工作表必须已开启筛选（表中存在筛选）；若无筛选可删则无需调用本接口。删除后将移除整个筛选状态和筛选范围。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.delete_filters
        """
        return self._invoke('sheet.delete_filters', {
            "sheet_name": sheet_name,})


    # 复制指定工作表。适用于按模板快速生成副本、保留原始工作表不动的场景
    def copy_worksheet(
        self,
        *,
        sheet_name: str,
        copy_first_sheet: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        复制指定工作表。适用于按模板快速生成副本、保留原始工作表不动的场景。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        copy_first_sheet（boolean/optional）：是否复制第一个工作表,若要复制第一个工作表必须带该参数且设置为 true
        API Command：sheet.copy_worksheet
        """
        return self._invoke('sheet.copy_worksheet', {
            "sheet_name": sheet_name,
            'copy_first_sheet': copy_first_sheet,
        })


    # 更新工作表名称或调整工作表顺序位置。支持重命名工作表，也支持相对于另一张工作表前后移动
    def update_worksheet(
        self,
        *,
        sheet_name: str,
        name: str = _UNSET,
        move_sheet_id: int = _UNSET,
        move_type: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        更新工作表名称或调整工作表顺序位置。支持重命名工作表，也支持相对于另一张工作表前后移动。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        name（string/optional）：新工作表名称
        move_sheet_id（integer/optional）：参照工作表 ID
        move_type（string/optional）：移动类型：`sheet_move_type_before` / `sheet_move_type_after`
        API Command：sheet.update_worksheet
        """
        return self._invoke('sheet.update_worksheet', {
            "sheet_name": sheet_name,
            'name': name,
            'move_sheet_id': move_sheet_id,
            'move_type': move_type,
        })


    # 在指定工作表中添加图表。支持柱形图、条形图、折线图、饼图、面积图、散点图、雷达图、股票图共 31 种类型
    def add_chart(
        self,
        *,
        sheet_name: str,
        chartType: str,
        sourceAddress: str,
        rectAddress: str,
        title: str,
        plotBy: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        在指定工作表中添加图表。支持柱形图、条形图、折线图、饼图、面积图、散点图、雷达图、股票图共 31 种类型。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        chartType（string/required）：图表类型（共 31 种，见 `param_detail`） [column_clustered|column_stacked|column_stacked_100|bar_clustered|bar_stacked|bar_stacked_100|line|line_stacked|line_stacked_100|line_markers|line_markers_stacked|line_markers_stacked_100|pie|pie_of_pie|bar_of_pie|doughnut|area|area_stacked|area_stacked_100|scatter|scatter_smooth|scatter_smooth_no_markers|scatter_lines|scatter_lines_no_markers|bubble|radar|radar_markers|radar_filled|stock_hlc|stock_vhlc|stock_ohlc|stock_vohlc]
        sourceAddress（string/required）：数据源地址，如 `A1:D5` 或跨表 `'数据表'!A1:D5`
        rectAddress（string/required）：图表摆放位置，如 `F1:L10`
        title（string/required）：图表标题
        plotBy（string/optional）：数据组织方式，`rows` 或 `columns`，默认 `columns` [rows|columns] (default: columns)
        API Command：sheet.add_chart
        """
        return self._invoke('sheet.add_chart', {
            "sheet_name": sheet_name,
            'chartType': chartType,
            'sourceAddress': sourceAddress,
            'rectAddress': rectAddress,
            'title': title,
            'plotBy': plotBy,
        })


    # 用源区域内容自动填充目标区域（常用于公式拖拽填充）
    def range_auto_fill(
        self,
        *,
        sheet_name: str,
        sourceAddress: str,
        targetAddress: str,
    ) -> Dict[str, Any]:
        """
        用源区域内容自动填充目标区域（常用于公式拖拽填充）。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        sourceAddress（string/required）：源区域地址，如 `A1:A5`（填充种子，须包含在 `targetAddress` 内）
        targetAddress（string/required）：目标区域地址，如 `A1:A10`（填充扩展范围，须包含 `sourceAddress`）
        API Command：sheet.range_auto_fill
        """
        return self._invoke('sheet.range_auto_fill', {
            "sheet_name": sheet_name,
            'sourceAddress': sourceAddress,
            'targetAddress': targetAddress,
        })


    # 获取指定工作表中所有图表的信息，包括标题、类型、位置、图例、坐标轴、数据系列等
    def get_chart_information(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        获取指定工作表中所有图表的信息，包括标题、类型、位置、图例、坐标轴、数据系列等。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        API Command：sheet.get_chart_information
        """
        return self._invoke('sheet.get_chart_information', {
            "sheet_name": sheet_name,})


    # 修改指定图表的属性
    def update_chart(
        self,
        *,
        sheet_name: str,
        index: int,
        updateType: str,
        title: str = _UNSET,
        chartType: str = _UNSET,
        sourceAddress: str = _UNSET,
        plotBy: str = _UNSET,
        rectAddress: str = _UNSET,
        hasLegend: bool = _UNSET,
        position: str = _UNSET,
        axisType: str = _UNSET,
        visible: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        修改指定图表的属性。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        index（integer/required）：图表索引（1-based，同 `sheet.get_chart_information` 返回编号）
        updateType（string/required）：操作类型，决定本次更新的目标属性 [title|type|data_source|position|legend|axis_title]
        title（string/optional）：标题文本（`updateType=title` 时为图表标题，`updateType=axis_title` 时为轴标题）
        chartType（string/optional）：图表类型（`updateType=type` 时必填，共 31 种） [column_clustered|column_stacked|column_stacked_100|bar_clustered|bar_stacked|bar_stacked_100|line|line_stacked|line_stacked_100|line_markers|line_markers_stacked|line_markers_stacked_100|pie|pie_of_pie|bar_of_pie|doughnut|area|area_stacked|area_stacked_100|scatter|scatter_smooth|scatter_smooth_no_markers|scatter_lines|scatter_lines_no_markers|bubble|radar|radar_markers|radar_filled|stock_hlc|stock_vhlc|stock_ohlc|stock_vohlc]
        sourceAddress（string/optional）：数据源地址（`updateType=data_source` 时必填），如 `A1:D5` 或跨表 `'数据表'!A1:D5`
        plotBy（string/optional）：数据组织方式（`updateType=data_source`），`rows` 或 `columns`，默认 `columns` [rows|columns] (default: columns)
        rectAddress（string/optional）：摆放位置（`updateType=position` 时必填），如 `F1:L10`
        hasLegend（boolean/optional）：是否显示图例（`updateType=legend` 时必填）
        position（string/optional）：图例位置（`updateType=legend`），`top` / `bottom` / `left` / `right` / `center` [top|bottom|left|right|center] (default: bottom)
        axisType（string/optional）：轴类型（`updateType=axis_title` 时必填），`category`（X 轴）或 `value`（Y 轴） [category|value]
        visible（boolean/optional）：是否显示坐标轴（`updateType=axis_title`），默认 `true` (default: true)
        API Command：sheet.update_chart
        """
        return self._invoke('sheet.update_chart', {
            "sheet_name": sheet_name,
            'index': index,
            'updateType': updateType,
            'title': title,
            'chartType': chartType,
            'sourceAddress': sourceAddress,
            'plotBy': plotBy,
            'rectAddress': rectAddress,
            'hasLegend': hasLegend,
            'position': position,
            'axisType': axisType,
            'visible': visible,
        })


    # 在指定工作表上创建数据透视表
    def create_pivot_table(
        self,
        *,
        sheet_name: str,
        sourceAddress: str,
        tableDestination: str = _UNSET,
        tableName: str = _UNSET,
        rowGrand: bool = _UNSET,
        columnGrand: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        在指定工作表上创建数据透视表。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        sourceAddress（string/required）：数据源地址，如 `A1:E100` 或跨表 `'Sheet1'!A1:E100`；不带 sheet 前缀时默认使用当前工作表
        tableDestination（string/optional）：透视表放置位置（如 `G1`），留空则自动放置
        tableName（string/optional）：透视表名称，留空则自动命名
        rowGrand（boolean/optional）：是否显示行总计，默认 `true` (default: true)
        columnGrand（boolean/optional）：是否显示列总计，默认 `true` (default: true)
        API Command：sheet.create_pivot_table
        """
        return self._invoke('sheet.create_pivot_table', {
            "sheet_name": sheet_name,
            'sourceAddress': sourceAddress,
            'tableDestination': tableDestination,
            'tableName': tableName,
            'rowGrand': rowGrand,
            'columnGrand': columnGrand,
        })


    # 合并指定区域内的单元格
    def merge_range(
        self,
        *,
        sheet_name: str,
        range: str,
        across: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        合并指定区域内的单元格。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（string/required）：单元格区域，如 `A1:C3`
        across（boolean/optional）：是否按行合并；`true` 表示每行内合并为一个单元格，`false` 或不传则整个区域合并为一个单元格 (default: false)
        API Command：sheet.merge_range
        """
        return self._invoke('sheet.merge_range', {
            "sheet_name": sheet_name,
            'range': range,
            'across': across,
        })


    # 对指定区域进行原地排序，保留格式和公式
    def range_sort(
        self,
        *,
        sheet_name: str,
        range: str,
        key: str,
        order: str = _UNSET,
        key2: str = _UNSET,
        order2: str = _UNSET,
        key3: str = _UNSET,
        order3: str = _UNSET,
        header: bool = _UNSET,
        match_case: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        对指定区域进行原地排序，保留格式和公式。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（string/required）：排序区域，如 `A1:D10`
        key（string/required）：第一排序字段，列字母（如 `B`）或列号（1-based）
        order（string/optional）：第一字段排序方向，`asc`（默认）或 `desc` [asc|desc] (default: asc)
        key2（string/optional）：第二排序字段（可选），列字母或列号（1-based）
        order2（string/optional）：第二字段排序方向，`asc` 或 `desc` [asc|desc]
        key3（string/optional）：第三排序字段（可选），列字母或列号（1-based）
        order3（string/optional）：第三字段排序方向，`asc` 或 `desc` [asc|desc]
        header（boolean/optional）：首行是否为表头，默认 `true` (default: true)
        match_case（boolean/optional）：是否区分大小写，默认 `false` (default: false)
        API Command：sheet.range_sort
        """
        return self._invoke('sheet.range_sort', {
            "sheet_name": sheet_name,
            'range': range,
            'key': key,
            'order': order,
            'key2': key2,
            'order2': order2,
            'key3': key3,
            'order3': order3,
            'header': header,
            'match_case': match_case,
        })


    # 修改指定透视表的属性或执行透视表操作
    def update_pivot_table(
        self,
        *,
        sheet_name: str,
        tableName: str,
        updateType: str,
        value: str = _UNSET,
        booleanValue: bool = _UNSET,
        rowFields: List[str] = _UNSET,
        columnFields: List[str] = _UNSET,
        pageFields: List[str] = _UNSET,
        fieldName: str = _UNSET,
        caption: str = _UNSET,
        function: str = _UNSET,
        formula: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        修改指定透视表的属性或执行透视表操作。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        tableName（string/required）：透视表名称，同 `sheet.get_pivot_tables` 返回的 `tableName`
        updateType（string/required）：操作类型 [set_source_data|add_fields|add_data_field|refresh|clear_all_filters|set_table_style|row_axis_layout|subtotal_location|set_grand_total_name|set_merge_labels|set_row_grand|set_column_grand|add_calculated_field|clear_table]
        value（string/optional）：字符串值，用于 `set_source_data` / `set_table_style` / `row_axis_layout` / `subtotal_location` / `set_grand_total_name`
        booleanValue（boolean/optional）：布尔值，用于 `set_merge_labels` / `set_row_grand` / `set_column_grand`
        rowFields（array[string]/optional）：行字段名称列表，用于 `add_fields`
        columnFields（array[string]/optional）：列字段名称列表，用于 `add_fields`
        pageFields（array[string]/optional）：页字段名称列表，用于 `add_fields`
        fieldName（string/optional）：字段名称，用于 `add_data_field` / `add_calculated_field`
        caption（string/optional）：值区域显示标题，用于 `add_data_field`
        function（string/optional）：汇总函数，用于 `add_data_field` [sum|count|average|max|min|product|count_nums|stdev|var] (default: sum)
        formula（string/optional）：公式表达式，用于 `add_calculated_field`，如 `= 利润 / 销售额`
        API Command：sheet.update_pivot_table
        """
        return self._invoke('sheet.update_pivot_table', {
            "sheet_name": sheet_name,
            'tableName': tableName,
            'updateType': updateType,
            'value': value,
            'booleanValue': booleanValue,
            'rowFields': rowFields,
            'columnFields': columnFields,
            'pageFields': pageFields,
            'fieldName': fieldName,
            'caption': caption,
            'function': function,
            'formula': formula,
        })


    # 修改指定透视表中的字段属性，或执行字段级操作
    def update_pivot_field(
        self,
        *,
        sheet_name: str,
        tableName: str,
        fieldName: str,
        updateType: str,
        value: str = _UNSET,
        order: str = _UNSET,
        sortFieldName: str = _UNSET,
        itemName: str = _UNSET,
        booleanValue: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        修改指定透视表中的字段属性，或执行字段级操作。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        tableName（string/required）：透视表名称，同 `sheet.get_pivot_tables` 返回的 `tableName`
        fieldName（string/required）：字段名称
        updateType（string/required）：操作类型 [set_orientation|set_position|set_function|set_caption|set_number_format|auto_sort|clear_all_filters|clear_label_filters|clear_value_filters|delete|set_item_visible]
        value（string/optional）：字符串值，用于 `set_orientation` / `set_function` / `set_caption` / `set_number_format` / `set_position`
        order（string/optional）：排序方式，用于 `auto_sort` [ascending|descending]
        sortFieldName（string/optional）：排序依据字段名称，用于 `auto_sort`
        itemName（string/optional）：数据项名称，用于 `set_item_visible`
        booleanValue（boolean/optional）：布尔值，用于 `set_item_visible`
        API Command：sheet.update_pivot_field
        """
        return self._invoke('sheet.update_pivot_field', {
            "sheet_name": sheet_name,
            'tableName': tableName,
            'fieldName': fieldName,
            'updateType': updateType,
            'value': value,
            'order': order,
            'sortFieldName': sortFieldName,
            'itemName': itemName,
            'booleanValue': booleanValue,
        })


    # 删除指定工作表中的整个数据透视表
    def delete_pivot_table(
        self,
        *,
        sheet_name: str,
        tableName: str,
    ) -> Dict[str, Any]:
        """
        删除指定工作表中的整个数据透视表。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        tableName（string/required）：透视表名称，同 `sheet.get_pivot_tables` 返回的 `tableName`
        API Command：sheet.delete_pivot_table
        """
        return self._invoke('sheet.delete_pivot_table', {
            "sheet_name": sheet_name,
            'tableName': tableName,
        })


    # 获取工作表中的数据透视表信息，并按参数逐层下钻：
    def get_pivot_tables(
        self,
        *,
        sheet_name: str,
        tableName: str = _UNSET,
        fieldName: str = _UNSET,
        category: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        获取工作表中的数据透视表信息，并按参数逐层下钻：。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        tableName（string/optional）：透视表名称；不传则返回透视表列表，传则进入字段或数据项层级
        fieldName（string/optional）：字段名称（必须传字段的 sourceName，而非 caption）；传 `tableName` 后再传 `fieldName` 则返回该字段的数据项
        category（string/optional）：字段类别筛选（仅 `tableName` 非空且 `fieldName` 为空时生效），留空返回全部字段 [row|column|data|page]
        API Command：sheet.get_pivot_tables
        """
        return self._invoke('sheet.get_pivot_tables', {
            "sheet_name": sheet_name,
            'tableName': tableName,
            'fieldName': fieldName,
            'category': category,
        })


    # 对指定区域执行自适应列宽或行高
    def auto_fit(
        self,
        *,
        sheet_name: str,
        range: str,
        fit_type: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        对指定区域执行自适应列宽或行高。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（string/required）：单元格区域，如 `A1:H10`（列宽）、`1:10`（行高）、`A:D`（列宽）
        fit_type（string/optional）：自适应类型 [columns|rows|auto] (default: auto)
        API Command：sheet.auto_fit
        """
        return self._invoke('sheet.auto_fit', {
            "sheet_name": sheet_name,
            'range': range,
            'fit_type': fit_type,
        })


    # 读取指定区域数据，返回每个单元格的 `type` 和 `value`
    def get_typed_value(
        self,
        *,
        sheet_name: str,
        range: str,
    ) -> Dict[str, Any]:
        """
        读取指定区域数据，返回每个单元格的 `type` 和 `value`。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（string/required）：单元格区域，如 `B2:B10`
        API Command：sheet.get_typed_value
        """
        return self._invoke('sheet.get_typed_value', {
            "sheet_name": sheet_name,
            'range': range,
        })


    # 提交高级单元格操作（CLI 驼峰协议，支持格式、公式、合并和图片）
    def update_range_data(
        self,
        *,
        sheet_name: str,
        rangeData: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        提交高级单元格操作（CLI 驼峰协议，支持格式、公式、合并和图片）。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        rangeData（array[object]/required）：⚠️ 单元格操作数组（必填，不可传单个对象），每项必须包含 `opType` 和坐标字段，详见 param_detail
        API Command：sheet.update_range_data
        """
        return self._invoke('sheet.update_range_data', {
            "sheet_name": sheet_name,
            'rangeData': rangeData,
        })


    # 在指定工作表中插入行或列。type=row 时需传 row_from/row_to，type=col 时需传 col_from/col_to
    def insert_rows_cols(
        self,
        *,
        sheet_name: str,
        type: str,
        row_from: int = _UNSET,
        row_to: int = _UNSET,
        col_from: int = _UNSET,
        col_to: int = _UNSET,
    ) -> Dict[str, Any]:
        """
        在指定工作表中插入行或列。type=row 时需传 row_from/row_to，type=col 时需传 col_from/col_to。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        type（string/required）：插入类型 [row|col]
        row_from（integer/optional）：插入起始行索引（type=row 时必填，0-based）
        row_to（integer/optional）：插入结束行索引（type=row 时必填）
        col_from（integer/optional）：插入起始列索引（type=col 时必填，0-based）
        col_to（integer/optional）：插入结束列索引（type=col 时必填）
        API Command：sheet.insert_rows_cols
        """
        return self._invoke('sheet.insert_rows_cols', {
            "sheet_name": sheet_name,
            'type': type,
            'row_from': row_from,
            'row_to': row_to,
            'col_from': col_from,
            'col_to': col_to,
        })


    # 调整指定区域的行高和列宽。width 和 height 至少传一个，单位 twip（twip = pixel × 1440 / dpi）
    def set_range_width_height(
        self,
        *,
        sheet_name: str,
        range: Dict[str, Any],
        width: int = _UNSET,
        height: int = _UNSET,
    ) -> Dict[str, Any]:
        """
        调整指定区域的行高和列宽。width 和 height 至少传一个，单位 twip（twip = pixel × 1440 / dpi）。

        sheet_name：本次操作的工作表名称，必填。

        文档使用初始化的 url，工作表由本次 sheet_name 指定；返回完整网关结果，不自动重试或翻页。
        range（object/required）：调整范围
        width（integer/optional）：列宽（twip），须 > 0
        height（integer/optional）：行高（twip），须 > 0
        API Command：sheet.set_range_width_height
        """
        return self._invoke('sheet.set_range_width_height', {
            "sheet_name": sheet_name,
            'range': range,
            'width': width,
            'height': height,
        })


# 来自 kdocs-cli 2.7.3 --help 的真实参数定义，不依赖其他本地文件。
_PARAMETER_DEFINITIONS = {
    'sheet.get_sheets_info': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of')],
    'sheet.add_sheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('before', 'object', 'optional'), ('after', 'object', 'optional'), ('end', 'boolean', 'optional'), ('defColWidth', 'integer', 'optional'), ('count', 'integer', 'optional'), ('name', 'string', 'optional')],
    'sheet.get_range_data': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'object', 'required')],
    'sheet.range_data_batch_update': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range_data', 'array[object]', 'required')],
    'sheet.update_sheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('move_sheet_id', 'integer', 'optional'), ('move_type', 'string', 'optional'), ('name', 'string', 'optional')],
    'sheet.delete_sheets': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_ids', 'array[integer]', 'optional')],
    'sheet.delete_range_data': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range_data', 'array[object]', 'required'), ('shift_type', 'string', 'optional')],
    'sheet.add_row': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range_data', 'array[object]', 'optional')],
    'sheet.find_range_data': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'object', 'required'), ('page', 'object', 'optional'), ('filter', 'object', 'optional'), ('ignore_hidden_cell', 'boolean', 'optional'), ('option_cols', 'array[integer]', 'optional'), ('show_total', 'boolean', 'optional')],
    'sheet.get_attachment_url': [('file_id', 'string', 'required'), ('filename', 'string', 'required'), ('url', 'string', 'one-of'), ('content_base64', 'string', 'one-of'), ('source_type', 'string', 'optional'), ('source', 'string', 'optional'), ('cover_id', 'string', 'optional'), ('scale', 'integer', 'optional'), ('map_id', 'string', 'optional'), ('Content-Type', 'string', 'required')],
    'sheet.list_protection_ranges': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required')],
    'sheet.create_protection_ranges': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheets_protection_infos', 'array[object]', 'required')],
    'sheet.update_protection_ranges': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheets_protection_infos', 'array[object]', 'required')],
    'sheet.delete_protection_ranges': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheets_protection_infos', 'array[object]', 'required')],
    'sheet.get_data_validations': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('col_from', 'integer', 'required'), ('col_to', 'integer', 'required'), ('row_from', 'integer', 'required'), ('row_to', 'integer', 'required')],
    'sheet.create_data_validations': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('args', 'object', 'required'), ('field_type', 'string', 'required'), ('range', 'object', 'required')],
    'sheet.update_data_validations': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('args', 'object', 'required'), ('field_type', 'string', 'required'), ('range', 'object', 'required')],
    'sheet.delete_data_validations': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'object', 'required')],
    'sheet.get_conditional_format_rules': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required')],
    'sheet.create_conditional_format_rules': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('rule', 'object', 'required')],
    'sheet.update_conditional_format_rules': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('rule', 'object', 'required')],
    'sheet.delete_conditional_format_rules': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('ranges', 'array[object]', 'required')],
    'sheet.list_float_images': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required')],
    'sheet.get_float_image': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('float_image_id', 'integer', 'required')],
    'sheet.create_float_images': [('file_id', 'string', 'required'), ('worksheet_id', 'integer', 'required'), ('sheet_id', 'integer', 'required'), ('tag', 'string', 'required'), ('x_pos', 'integer', 'required'), ('y_pos', 'integer', 'required'), ('attachment_id', 'string', 'optional'), ('upload_id', 'string', 'optional'), ('url', 'string', 'optional'), ('width', 'integer', 'optional'), ('height', 'integer', 'optional'), ('frontend_lt', 'object', 'optional')],
    'sheet.update_float_images': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('float_image_id', 'integer', 'required'), ('left', 'integer', 'optional'), ('right', 'integer', 'optional'), ('top', 'integer', 'optional'), ('bottom', 'integer', 'optional'), ('x_pos', 'integer', 'optional'), ('y_pos', 'integer', 'optional'), ('width', 'integer', 'optional'), ('height', 'integer', 'optional'), ('frontend_lt', 'object', 'optional'), ('frontend_rb', 'object', 'optional')],
    'sheet.delete_float_images': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('float_image_id', 'integer', 'required')],
    'sheet.get_filters': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required')],
    'sheet.open_filters': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('expand_filter_range', 'boolean', 'required'), ('range', 'object', 'required')],
    'sheet.update_filters': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('col', 'integer', 'required'), ('condition', 'object', 'required')],
    'sheet.delete_filters': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required')],
    'sheet.copy_worksheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('copy_first_sheet', 'boolean', 'optional')],
    'sheet.update_worksheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('name', 'string', 'optional'), ('move_sheet_id', 'integer', 'optional'), ('move_type', 'string', 'optional')],
    'sheet.add_chart': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('chartType', 'string', 'required'), ('sourceAddress', 'string', 'required'), ('rectAddress', 'string', 'required'), ('title', 'string', 'required'), ('plotBy', 'string', 'optional')],
    'sheet.range_auto_fill': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('sourceAddress', 'string', 'required'), ('targetAddress', 'string', 'required')],
    'sheet.get_chart_information': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required')],
    'sheet.update_chart': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('index', 'integer', 'required'), ('updateType', 'string', 'required'), ('title', 'string', 'optional'), ('chartType', 'string', 'optional'), ('sourceAddress', 'string', 'optional'), ('plotBy', 'string', 'optional'), ('rectAddress', 'string', 'optional'), ('hasLegend', 'boolean', 'optional'), ('position', 'string', 'optional'), ('axisType', 'string', 'optional'), ('visible', 'boolean', 'optional')],
    'sheet.create_pivot_table': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('sourceAddress', 'string', 'required'), ('tableDestination', 'string', 'optional'), ('tableName', 'string', 'optional'), ('rowGrand', 'boolean', 'optional'), ('columnGrand', 'boolean', 'optional')],
    'sheet.merge_range': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'string', 'required'), ('across', 'boolean', 'optional')],
    'sheet.range_sort': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'string', 'required'), ('key', 'string', 'required'), ('order', 'string', 'optional'), ('key2', 'string', 'optional'), ('order2', 'string', 'optional'), ('key3', 'string', 'optional'), ('order3', 'string', 'optional'), ('header', 'boolean', 'optional'), ('match_case', 'boolean', 'optional')],
    'sheet.update_pivot_table': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('tableName', 'string', 'required'), ('updateType', 'string', 'required'), ('value', 'string', 'optional'), ('booleanValue', 'boolean', 'optional'), ('rowFields', 'array[string]', 'optional'), ('columnFields', 'array[string]', 'optional'), ('pageFields', 'array[string]', 'optional'), ('fieldName', 'string', 'optional'), ('caption', 'string', 'optional'), ('function', 'string', 'optional'), ('formula', 'string', 'optional')],
    'sheet.update_pivot_field': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('tableName', 'string', 'required'), ('fieldName', 'string', 'required'), ('updateType', 'string', 'required'), ('value', 'string', 'optional'), ('order', 'string', 'optional'), ('sortFieldName', 'string', 'optional'), ('itemName', 'string', 'optional'), ('booleanValue', 'boolean', 'optional')],
    'sheet.delete_pivot_table': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('tableName', 'string', 'required')],
    'sheet.get_pivot_tables': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('tableName', 'string', 'optional'), ('fieldName', 'string', 'optional'), ('category', 'string', 'optional')],
    'sheet.auto_fit': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'string', 'required'), ('fit_type', 'string', 'optional')],
    'sheet.get_typed_value': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'string', 'required')],
    'sheet.update_range_data': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'optional'), ('rangeData', 'array[object]', 'required')],
    'sheet.insert_rows_cols': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('type', 'string', 'required'), ('row_from', 'integer', 'optional'), ('row_to', 'integer', 'optional'), ('col_from', 'integer', 'optional'), ('col_to', 'integer', 'optional')],
    'sheet.set_range_width_height': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('worksheet_id', 'integer', 'required'), ('range', 'object', 'required'), ('width', 'integer', 'optional'), ('height', 'integer', 'optional')],
}
