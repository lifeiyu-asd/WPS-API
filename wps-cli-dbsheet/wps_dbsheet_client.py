"""WPS 多维表格单文件 Requests 客户端：统一初始化、HTTP 请求和 80 个直接调用的方法。"""

import json
import platform
import secrets
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import requests


DEFAULT_ENDPOINT = "https://mcp-center.wps.cn/skill_hub/api/v1/tool"
_UNSET: Any = object()
CLI_VERSION = '2.7.3'


class WPSDBSheetError(RuntimeError):
    """HTTP、网关和业务错误；不保存请求令牌或认证头。"""

    # 创建接口调用异常，保存状态和错误信息
    def __init__(self, message: str, *, code: Any = None, status_code: Optional[int] = None, details: Any = None):
        """输入错误说明、网关码、HTTP 状态和附加信息，创建异常。"""
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details


class WPSDBSheetClient:
    """直接发送 HTTP 请求，运行时不依赖 dbsheet-cli。"""

    # 初始化文档分享链接和 Skill Token，表名在每次业务调用时指定
    def __init__(self, url: str, token: str):
        """
        输入完整文档分享链接和 Skill Token，创建可操作该文档不同数据表的客户端。

        需要数据表的业务方法通过 sheet_name 指定表名；初始化不发请求。
        网关、30 秒超时、客户端标识及连接池均由内部管理，默认直连。
        """
        if not isinstance(token, str) or not token.strip():
            raise ValueError("请提供金山文档 Skill Token")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("url 必须是完整文档分享链接")
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("url 必须是有效的 HTTP/HTTPS 文档分享链接")
        self.url = url.strip()
        self._token = token.strip()
        self.endpoint = DEFAULT_ENDPOINT
        self.timeout = 30
        self._client_id = secrets.token_hex(8)
        self._session = requests.Session()
        self._session.trust_env = False

    # 生成认证和请求来源头
    def _get_headers(self) -> Dict[str, str]:
        """无输入，返回与已核对 CLI 协议一致的认证和来源头；每次调用生成新的运行 ID。"""
        system_name = {"Windows": "windows", "Darwin": "darwin", "Linux": "linux"}.get(platform.system(), "unknown")
        machine = platform.machine().lower()
        architecture = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
        return {
            "Authorization": "Bearer " + self._token,
            "Content-Type": "application/json",
            "User-Agent": f"dbsheet-cli/{CLI_VERSION} ({system_name}/{architecture})",
            "X-Cli-Version": CLI_VERSION,
            "X-Client-Id": self._client_id,
            "X-Client-Source": "unknown",
            "X-Request-Source": "dbsheet",
            "X-Run-Id": secrets.token_hex(8),
        }

    # 解析 JSON 或 SSE 事件流响应
    def _decode_response(self, response: requests.Response) -> Any:
        """
        输入 HTTP 响应，解码普通 JSON 或 SSE result 事件，返回实际网关结果。

        SSE 协议使用 UTF-8；直接按字节解码，避免 requests 将未声明 charset 的中文误解码。
        此方法只处理本次响应，不发起额外请求，不重试业务操作。
        """
        text = response.content.decode("utf-8-sig")
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/event-stream" not in content_type and not text.lstrip().startswith(("event:", "data:", ":")):
            return json.loads(text)

        events = []
        event_type = "message"
        data_lines = []
        # 末尾补空行，兼容最后一个事件没有空行终止的情况。
        for line in text.splitlines() + [""]:
            if not line:
                if data_lines:
                    events.append((event_type, "\n".join(data_lines)))
                event_type, data_lines = "message", []
                continue
            if line.startswith(":"):
                continue
            field, separator, value = line.partition(":")
            if not separator:
                continue
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                event_type = value
            elif field == "data":
                data_lines.append(value)

        # 优先返回明确的最终结果，不能将进度消息当作业务成功。
        results = [data for kind, data in events if kind == "result"]
        errors = [data for kind, data in events if kind == "error"]
        if results:
            return json.loads(results[-1])
        if errors:
            failure = json.loads(errors[-1])
            message = (failure.get("message") or failure.get("msg") or "SSE 返回错误事件") if isinstance(failure, dict) else "SSE 返回错误事件"
            raise WPSDBSheetError(str(message), details={"event": "error"})
        # 兼容未命名事件承载 JSON 的标准 SSE 格式。
        for kind, data in reversed(events):
            if kind != "message" or data.strip() == "[DONE]":
                continue
            try:
                candidate = json.loads(data)
            except ValueError:
                continue
            if isinstance(candidate, dict) and "code" in candidate:
                return candidate
        raise ValueError("SSE 响应中没有可用的 result 事件")

    # 发送 HTTP 请求并处理响应和错误
    def _request(self, tool: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        输入 API Command 和参数字典，POST 到工具网关，返回完整 JSON 响应。

        请求体为 {"tool": tool, "args": args}；不自动翻页，不自动重试，不截取 data。
        此方法允许按原始工具名调用，参数由服务端校验；80 个具名方法额外做顶层参数检查。
        """
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError("tool 必须是非空 API Command")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError("args 必须是参数字典")
        body = {"tool": tool, "args": args}
        try:
            json.dumps(body, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("参数必须可编码为 JSON，不能包含 NaN、无穷值或 Python 对象") from error
        try:
            response = self._session.post(
                self.endpoint,
                json=body,
                headers=self._get_headers(),
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            message = "代理连接失败" if isinstance(error, requests.exceptions.ProxyError) else "网络请求失败"
            raise WPSDBSheetError(message + "，工具：" + tool, details={"tool": tool, "state_uncertain": True}) from error
        try:
            payload = self._decode_response(response)
        except (ValueError, UnicodeError) as error:
            content_type = response.headers.get("Content-Type", "未知")
            raise WPSDBSheetError(
                "接口响应解析失败，HTTP " + str(response.status_code) + "，类型：" + content_type + "，工具：" + tool,
                status_code=response.status_code,
                details={"tool": tool, "content_type": content_type, "response_bytes": len(response.content), "state_uncertain": True},
            ) from error
        if not isinstance(payload, dict):
            raise WPSDBSheetError("接口响应不是 JSON 对象", status_code=response.status_code)
        code = payload.get("code")
        if not 200 <= response.status_code < 300 or (code is not None and str(code) != "0"):
            message = payload.get("msg") or payload.get("message") or payload.get("error") or "WPS 网关调用失败"
            raise WPSDBSheetError(str(message), code=code, status_code=response.status_code, details=payload)
        # 网关返回成功也不改写内部工具结果；保留部分成功、异步任务等原有响应语义。
        return payload

    # 校验接口参数并发起调用
    def _call_function(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """输入已注册命令和参数，校验顶层类型、必填项及三选一/二选一关系，再发 HTTP 请求。"""
        metadata = CATALOG["tools"][tool]
        parameters = metadata["parameters"]
        definitions = {parameter["name"]: parameter for parameter in parameters}
        unknown = set(args) - set(definitions)
        if unknown:
            raise ValueError("未知参数：" + ", ".join(sorted(unknown)))
        alternatives = []
        for parameter in parameters:
            name = parameter["name"]
            if parameter["requirement"] == "required" and (name not in args or args[name] is None):
                raise ValueError("缺少必填参数：" + name)
            if parameter["requirement"] == "one-of":
                alternatives.append(name)
            if name not in args or args[name] is None:
                continue
            value = args[name]
            kind = parameter["type"]
            valid = {
                "string": lambda: isinstance(value, str),
                "integer": lambda: isinstance(value, int) and not isinstance(value, bool),
                "number": lambda: isinstance(value, (int, float)) and not isinstance(value, bool),
                "boolean": lambda: isinstance(value, bool),
                "object": lambda: isinstance(value, dict),
                "array": lambda: isinstance(value, list),
                "array[object]": lambda: isinstance(value, list) and all(isinstance(item, dict) for item in value),
                "array[string]": lambda: isinstance(value, list) and all(isinstance(item, str) for item in value),
            }[kind]()
            if not valid:
                raise ValueError(name + " 类型必须为 " + kind)
        if alternatives:
            present = [name for name in alternatives if name in args and args[name] not in (None, "")]
            if len(present) != 1:
                raise ValueError("以下参数必须且只能提供一个：" + ", ".join(alternatives))
        return self._request(tool=tool, args=args)

    # 关闭客户端连接池
    def close(self) -> None:
        """无输入，关闭本客户端创建的连接池。"""
        self._session.close()

    # 进入 with 上下文，返回客户端
    def __enter__(self) -> "WPSDBSheetClient":
        """无输入，返回客户端自身，支持 with 语句。"""
        return self

    # 退出 with 上下文，释放连接
    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        """输入上下文异常信息，释放自有连接池，不吞掉异常。"""
        self.close()


    # 根据原始工具名直接调用接口
    def call(self, tool: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """输入原始工具名和参数字典，直接请求并返回完整响应；不填入默认文件或表。"""
        return self._request(tool=tool, args=args)

    # 补齐初始化配置并调用业务接口
    def _invoke(self, tool: str, values: Dict[str, Any]) -> Dict[str, Any]:
        """输入业务参数，使用固定文档和本次调用的表名，校验后返回 HTTP JSON 响应。"""
        args = {key: value for key, value in values.items() if key != "self" and value is not _UNSET}
        # 新建文件的 sheet_name 是待创建表名，属于原生业务参数，不能提前移除。
        table_name = args.pop("sheet_name", None) if tool.startswith("dbsheet.") else None
        if tool == "read_file" and args.get("sheet_name") is None:
            args.pop("sheet_name", None)
        definitions = {item["name"]: item for item in CATALOG["tools"][tool]["parameters"]}
        document_keys = {"url", "link_id", "file_id"}
        uses_document = document_keys.issubset(definitions) and all(
            definitions[name]["requirement"] == "one-of" for name in document_keys
        )
        if uses_document:
            args["url"] = self.url
        if tool.startswith("dbsheet.") and "sheet_id" in definitions:
            if table_name is not None:
                args["sheet_id"] = self._resolve_sheet_id(args, table_name)
            elif definitions["sheet_id"]["requirement"] == "required":
                raise ValueError("本次调用必须传入 sheet_name 数据表名称")
        if tool == "upload_attachment":
            payload = self._request("get_file_info", {"url": self.url})
            data = payload.get("data")
            value = data.get("id") if isinstance(data, dict) else None
            if not isinstance(value, str) or not value:
                raise WPSDBSheetError("无法解析文档文件 ID，附件上传尚未发送")
            args["file_id"] = value
        # 附件上传的 url 是待上传资源地址，新建文件的 sheet_name 是新表名，均属业务参数。
        return self._call_function(tool=tool, args=args)

    # 根据数据表名称查询对应的数据表 ID
    def _resolve_sheet_id(self, args: Dict[str, Any], sheet_name: str) -> int:
        """
        输入当前文档定位参数和数据表名称，查询完整结构，返回唯一匹配的数据表 ID。

        按名称精确匹配；无匹配、重名、无权限或结构异常时直接报错，不执行后续写入。
        每次按名称调用均重新读取结构，避免表改名、删除重建或切换文档后复用错误的 ID。
        """
        if not isinstance(sheet_name, str) or not sheet_name.strip():
            raise ValueError("sheet_name 必须是非空数据表名称")
        locator = {name: args[name] for name in ("url", "link_id", "file_id") if name in args}
        # 直接走底层校验和请求，不使用 get_schema()，避免再次套用默认表名造成递归。
        try:
            payload = self._call_function("dbsheet.get_schema", locator)
        except WPSDBSheetError as error:
            # 查询结构失败后立即停止，本次外层记录写入尚未发送。
            details = dict(error.details) if isinstance(error.details, dict) else {}
            details.update({"stage": "resolve_sheet_name", "state_uncertain": False, "target_operation_sent": False})
            raise WPSDBSheetError(
                "查询数据表结构失败，目标记录操作尚未发送：" + str(error),
                code=error.code, status_code=error.status_code, details=details,
            ) from error
        container = payload
        sheets = None
        for _ in range(5):
            if not isinstance(container, dict):
                break
            if isinstance(container.get("sheets"), list):
                sheets = container["sheets"]
                break
            if isinstance(container.get("detail"), dict):
                container = container["detail"]
            elif isinstance(container.get("data"), dict):
                container = container["data"]
            else:
                break
        if sheets is None:
            raise WPSDBSheetError("无法从结构响应读取数据表列表，未执行目标操作", details=payload)
        matches = [sheet for sheet in sheets if isinstance(sheet, dict) and sheet.get("name") == sheet_name]
        if not matches:
            raise WPSDBSheetError("找不到数据表：" + sheet_name)
        if len(matches) > 1:
            raise WPSDBSheetError("数据表名称重复，无法唯一定位，请先重命名：" + sheet_name)
        value = matches[0].get("id")
        if isinstance(value, str) and value.isascii() and value.isdigit():
            value = int(value)
        if not isinstance(value, int) or isinstance(value, bool):
            raise WPSDBSheetError("数据表结构中返回了无效 ID，未执行目标操作")
        return value

    # 获取文档结构（表/字段/视图）
    def get_schema(
        self,
        *,
        sheet_name: Optional[str] = None,
        reserve_no_permission_sheet: bool = _UNSET,
        show_very_hidden: bool = _UNSET,
        include_all_record_ids: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        获取文档结构（表/字段/视图）。

        sheet_name：可选表名，None 表示查询全文档。
        
        输入参数：
        reserve_no_permission_sheet（boolean/optional）：是否保留无权限的表 (default: false)
        show_very_hidden（boolean/optional）：是否显示深度隐藏的表 (default: true)
        include_all_record_ids（boolean/optional）：是否返回所有记录 ID (default: false)
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.get_schema
        """
        return self._invoke('dbsheet.get_schema', {
            "sheet_name": sheet_name,
            'reserve_no_permission_sheet': reserve_no_permission_sheet,
            'show_very_hidden': show_very_hidden,
            'include_all_record_ids': include_all_record_ids,
        })

    # 创建数据表
    def create_sheet(
        self,
        *,
        name: str,
        sync_type: str = _UNSET,
        after_sheet_id: int = _UNSET,
        before_sheet_id: int = _UNSET,
        views: List[Any],
        fields: List[Any],
    ) -> Dict[str, Any]:
        """
        创建数据表。
        
        输入参数：
        name（string/required）：数据表名称
        sync_type（string/optional）：同步类型 (default: None)
        after_sheet_id（integer/optional）：插入到指定数据表之后
        before_sheet_id（integer/optional）：插入到指定数据表之前
        views（array/required）：初始视图列表（见 param_detail 视图类型枚举）
        fields（array/required）：初始字段列表（见 param_detail 字段类型枚举与参数明细）；字段配置直接平铺在字段对象根级（无 `data` 包装层）
        
        文档使用初始化的 url；不需要指定数据表。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.create_sheet
        """
        return self._invoke('dbsheet.create_sheet', {
            'name': name,
            'sync_type': sync_type,
            'after_sheet_id': after_sheet_id,
            'before_sheet_id': before_sheet_id,
            'views': views,
            'fields': fields,
        })

    # 修改数据表名称
    def update_sheet(
        self,
        *,
        sheet_name: str,
        name: str = _UNSET,
        prefer_id: bool = _UNSET,
        primary_field: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        修改数据表名称。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        name（string/optional）：新名称
        prefer_id（boolean/optional）：是否使用字段 ID 作为 key
        primary_field（string/optional）：主字段名称
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.update_sheet
        """
        return self._invoke('dbsheet.update_sheet', {
            "sheet_name": sheet_name,
            'name': name,
            'prefer_id': prefer_id,
            'primary_field': primary_field,
        })

    # 删除数据表
    def delete_sheet(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        删除数据表。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.delete_sheet
        """
        return self._invoke('dbsheet.delete_sheet', {
            "sheet_name": sheet_name,})

    # 创建视图
    def create_view(
        self,
        *,
        sheet_name: str,
        name: str,
        type: str,
        prefer_id: bool = _UNSET,
        group_field: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        创建视图。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        name（string/required）：视图名称
        type（string/required）：视图类型（首字母大写），禁止小写 [Grid|Kanban|Gallery|Form|Gantt|Calendar|Query]
        prefer_id（boolean/optional）：是否使用字段 ID 和选项 ID 标识
        group_field（string/optional）：分组字段名称
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.create_view
        """
        return self._invoke('dbsheet.create_view', {
            "sheet_name": sheet_name,
            'name': name,
            'type': type,
            'prefer_id': prefer_id,
            'group_field': group_field,
        })

    # 更新视图配置
    def update_view(
        self,
        *,
        sheet_name: str,
        view_id: str,
        name: str = _UNSET,
        prefer_id: bool = _UNSET,
        order_fields: List[Any] = _UNSET,
        fields_attribute: List[Any] = _UNSET,
        height: int = _UNSET,
        widths: List[Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        更新视图配置。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        name（string/optional）：新视图名称
        prefer_id（boolean/optional）：是否使用字段 ID 和选项 ID 标识
        order_fields（array/optional）：字段排列顺序，字段名数组（非字段 ID），需与表中所有字段一一对应
        fields_attribute（array/optional）：字段显隐属性，每项包含 `field`（字段名）和 `hidden`（布尔值）
        height（integer/optional）：记录行高（Twip 单位），Grid 视图专属
        widths（array/optional）：字段列宽配置，每项包含 `field`（字段名）和 `width`（整数值），Grid 视图专属
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.update_view
        """
        return self._invoke('dbsheet.update_view', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'name': name,
            'prefer_id': prefer_id,
            'order_fields': order_fields,
            'fields_attribute': fields_attribute,
            'height': height,
            'widths': widths,
        })

    # 删除视图
    def delete_view(
        self,
        *,
        sheet_name: str,
        view_id: str,
    ) -> Dict[str, Any]:
        """
        删除视图。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.delete_view
        """
        return self._invoke('dbsheet.delete_view', {
            "sheet_name": sheet_name,
            'view_id': view_id,
        })

    # 批量创建字段
    def create_fields(
        self,
        *,
        sheet_name: str,
        fields: List[Any],
        prefer_id: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        批量创建字段。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        fields（array/required）：待创建字段列表；每项为对象，须含 `name`、`type`，类型专属属性直接平铺在字段对象上（无 `data` 包装层），见 param_detail
        prefer_id（boolean/optional）：默认 `false`（以字段**名称**解析关联）。为 `true` 时，**Lookup** 的 `linkField`/`lookupField`、**LastModifiedBy**/**LastModifiedTime** 的 `watchedField` 等须传**字段 id**
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.create_fields
        """
        return self._invoke('dbsheet.create_fields', {
            "sheet_name": sheet_name,
            'fields': fields,
            'prefer_id': prefer_id,
        })

    # 批量更新字段
    def update_fields(
        self,
        *,
        sheet_name: str,
        fields: List[Any],
        prefer_id: bool = _UNSET,
        omit_failure: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        批量更新字段。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        fields（array/required）：待更新字段列表；每项为对象，必须含 `id`，其余可更新属性与创建字段一致（见 param_detail）
        prefer_id（boolean/optional）：是否使用字段 ID 标识字段和选项，默认 `false`。为 `true` 时，Lookup 的 `linkField`/`lookupField`、LastModifiedBy/LastModifiedTime 的 `watchedField` 等须传字段 id (default: false)
        omit_failure（boolean/optional）：是否忽略单个字段写入错误并继续后续字段，默认 `false` (default: false)
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.update_fields
        """
        return self._invoke('dbsheet.update_fields', {
            "sheet_name": sheet_name,
            'fields': fields,
            'prefer_id': prefer_id,
            'omit_failure': omit_failure,
        })

    # 批量删除字段
    def delete_fields(
        self,
        *,
        sheet_name: str,
        fields: List[Any],
    ) -> Dict[str, Any]:
        """
        批量删除字段。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        fields（array/required）：要删除的字段列表，每项包含 `id`
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.delete_fields
        """
        return self._invoke('dbsheet.delete_fields', {
            "sheet_name": sheet_name,
            'fields': fields,
        })

    # 批量新增记录，自动包装 fields
    def add_records(
        self,
        records: List[Dict[str, Any]],
        *,
        sheet_name: str,
        prefer_id: bool = _UNSET,
        value_prefer_id: bool = _UNSET,
        omit_failure: bool = _UNSET,
        text_value: str = _UNSET,
        link_value: str = _UNSET,
        add_select_item: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        批量新增记录，直接传入字段字典列表，无需自行包装 fields。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        records（array[object]/required）：每个元素是一条记录，例如 [{"姓名": "张三"}, {"姓名": "李四"}]。
        prefer_id（boolean/optional）：是否使用字段 ID 作为 key；默认 false（使用字段名），为 `true` 时 `fields` 内部的 key 应为字段 ID
        value_prefer_id（boolean/optional）：是否使用选项 ID 作为 选项值，默认为 false
        omit_failure（boolean/optional）：单条记录创建失败是否不中断整批请求，默认为 false
        text_value（string/optional）：响应返回值格式：`original` 返回原始值（默认）、`text` 返回文本值、`compound` 同时返回原始值和文本值
        link_value（string/optional）：关联字段响应格式：`id` 仅返回关联记录 id（默认）；`all` 返回 id 和文本
        add_select_item（boolean/optional）：是否自动新增不存在的选项，默认 true
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.create_records
        """
        if not isinstance(records, list) or not records or not all(isinstance(record, dict) and record for record in records):
            raise ValueError("records 必须是非空字段字典列表")
        return self._invoke('dbsheet.create_records', {
            "sheet_name": sheet_name,
            'records': [{"fields": record} for record in records],
            'prefer_id': prefer_id,
            'value_prefer_id': value_prefer_id,
            'omit_failure': omit_failure,
            'text_value': text_value,
            'link_value': link_value,
            'add_select_item': add_select_item,
        })

    # 批量更新记录
    def update_records(
        self,
        *,
        sheet_name: str,
        records: List[Dict[str, Any]],
        prefer_id: bool = _UNSET,
        value_prefer_id: bool = _UNSET,
        omit_failure: bool = _UNSET,
        text_value: str = _UNSET,
        link_value: str = _UNSET,
        add_select_item: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        批量更新记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        records（array[object]/required）：要更新的记录列表，每个元素包含 `id`（记录 ID）和 `fields`（序列化 JSON 字符串）
        prefer_id（boolean/optional）：是否使用字段 ID 作为 key；默认 false（使用字段名），为 `true` 时 `fields` 内部的 key 应为字段 ID
        value_prefer_id（boolean/optional）：是否使用选项 ID 作为 选项值，默认为 false
        omit_failure（boolean/optional）：单条记录创建失败是否不中断整批请求，默认为 false
        text_value（string/optional）：响应返回值格式：`original` 返回原始值（默认）、`text` 返回文本值、`compound` 同时返回原始值和文本值
        link_value（string/optional）：关联字段响应格式：`id` 仅返回关联记录 id（默认）；`all` 返回 id 和文本
        add_select_item（boolean/optional）：是否自动新增不存在的选项，默认 true
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.update_records
        """
        return self._invoke('dbsheet.update_records', {
            "sheet_name": sheet_name,
            'records': records,
            'prefer_id': prefer_id,
            'value_prefer_id': value_prefer_id,
            'omit_failure': omit_failure,
            'text_value': text_value,
            'link_value': link_value,
            'add_select_item': add_select_item,
        })

    # 按条件查询记录，支持字段选择和分页
    def query_records(
        self,
        filters: Optional[Dict[str, Any]] = None,
        fields: Optional[List[str]] = None,
        offset: str = "",
        limit: int = 100,
        *,
        sheet_name: str,
        view_id: str = _UNSET,
        max_records: int = _UNSET,
        prefer_id: bool = _UNSET,
        text_value: str = _UNSET,
        link_value: str = _UNSET,
        show_record_extra_info: bool = _UNSET,
        show_fields_info: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        根据条件查询记录，支持指定字段与游标分页。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        filters（dict/optional）：筛选条件，使用 mode/criteria/op 格式；None 表示不筛选。
        fields（list/optional）：返回字段名称或 ID；None 表示返回所有字段。
        offset（string/optional）：翻页游标，首页为 ""，后续使用服务端返回值，不能自行累加行数。
        limit（integer/optional）：每页记录数，默认 100，对应网关的 page_size。
        view_id（string/optional）：按指定视图返回记录
        max_records（integer/optional）：最多返回的记录总数，上限 100
        prefer_id（boolean/optional）：是否使用字段 ID 和选项 ID 标识，为 true 时参数内全部 field/fields 均按 ID 解析
        text_value（string/optional）：文本值格式：`"original"`（原始值）/ `"text"`（文本值）/ `"compound"`（原始值和文本值）
        link_value（string/optional）：关联字段值格式：`"id"`（仅返回 ID）/ `"all"`（返回 ID 和文本）
        show_record_extra_info（boolean/optional）：为 true 时额外返回创建者、创建时间、最后修改者、最后修改时间
        show_fields_info（boolean/optional）：为 true 时额外返回 fields 结构体，展示字段定义信息（类似 get_schema 中的 fields）
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.list_records
        """
        return self._invoke('dbsheet.list_records', {
            "sheet_name": sheet_name,
            'page_size': limit,
            'offset': offset,
            'view_id': view_id,
            'max_records': max_records,
            'fields': fields if fields is not None else _UNSET,
            'filter': filters if filters is not None else _UNSET,
            'prefer_id': prefer_id,
            'text_value': text_value,
            'link_value': link_value,
            'show_record_extra_info': show_record_extra_info,
            'show_fields_info': show_fields_info,
        })

    # 获取单条记录
    def get_record(
        self,
        *,
        sheet_name: str,
        record_id: str,
        prefer_id: bool = _UNSET,
        text_value: str = _UNSET,
        link_value: str = _UNSET,
        show_record_extra_info: bool = _UNSET,
        show_fields_info: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        获取单条记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        record_id（string/required）：记录 ID
        prefer_id（boolean/optional）：是否使用字段 ID 和选项 ID 标识
        text_value（string/optional）：文本值格式：`"original"`（原始值）/ `"text"`（文本值）/ `"compound"`（原始值和文本值）
        link_value（string/optional）：关联字段值格式：`"id"`（仅返回 ID）/ `"all"`（返回 ID 和文本）
        show_record_extra_info（boolean/optional）：为 true 时额外返回创建者、创建时间、最后修改者、最后修改时间
        show_fields_info（boolean/optional）：为 true 时额外返回 fields 结构体，展示字段定义信息（类似 get_schema 中的 fields）
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.get_record
        """
        return self._invoke('dbsheet.get_record', {
            "sheet_name": sheet_name,
            'record_id': record_id,
            'prefer_id': prefer_id,
            'text_value': text_value,
            'link_value': link_value,
            'show_record_extra_info': show_record_extra_info,
            'show_fields_info': show_fields_info,
        })

    # 批量删除记录
    def delete_records(
        self,
        *,
        sheet_name: str,
        records: List[Dict[str, Any]],
        mode: str = _UNSET,
        is_batch: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        批量删除记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        records（array[object]/required）：要删除的记录列表（对象数组）
        mode（string/optional）：删除模式，默认 `include`；`all` 表示删除所有记录 [include|all] (default: include)
        is_batch（boolean/optional）：是否批量删除，默认 `false` (default: false)
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.delete_records
        """
        return self._invoke('dbsheet.delete_records', {
            "sheet_name": sheet_name,
            'records': records,
            'mode': mode,
            'is_batch': is_batch,
        })

    # 查询全部 Hook 订阅
    def list_webhooks(
        self,
    ) -> Dict[str, Any]:
        """
        查询全部 Hook 订阅。
        
        输入参数：
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.list_webhooks
        """
        return self._invoke('dbsheet.list_webhooks', {})

    # 创建 Hook 订阅
    def create_webhook(
        self,
        *,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        创建 Hook 订阅。
        
        输入参数：
        body（object/required）：JSON 请求体，包含 command、data、callback_url
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.create_webhook
        """
        return self._invoke('dbsheet.create_webhook', {
            'body': body,
        })

    # 取消 Hook 订阅
    def delete_webhook(
        self,
        *,
        hook_id: str,
        body: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        取消 Hook 订阅。
        
        输入参数：
        hook_id（string/required）：Hook 订阅 ID
        body（object/optional）：JSON 请求体，补充附加字段；可省略或传 {}
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.delete_webhook
        """
        return self._invoke('dbsheet.delete_webhook', {
            'hook_id': hook_id,
            'body': body,
        })

    # 打开分享视图
    def share_open_view(
        self,
        *,
        sheet_name: str,
        view_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        打开分享视图。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID（必填；缺失时提示用户缺少 `视图 ID`）
        body（object/required）：JSON 请求体；**须同时包含** `permission`、`share_to`、`view_type` 三个键，缺一则视为参数不齐
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_open_view
        """
        return self._invoke('dbsheet.share_open_view', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'body': body,
        })

    # 查询视图是否已开启分享
    def share_view_status(
        self,
        *,
        sheet_name: str,
        view_id: str,
    ) -> Dict[str, Any]:
        """
        查询视图是否已开启分享。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_view_status
        """
        return self._invoke('dbsheet.share_view_status', {
            "sheet_name": sheet_name,
            'view_id': view_id,
        })

    # 查询分享链接信息
    def share_get_link_info(
        self,
        *,
        sheet_name: str,
        view_id: str,
        share_id: str,
    ) -> Dict[str, Any]:
        """
        查询分享链接信息。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        share_id（string/required）：分享链接 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_get_link_info
        """
        return self._invoke('dbsheet.share_get_link_info', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'share_id': share_id,
        })

    # 关闭分享视图
    def share_close_view(
        self,
        *,
        sheet_name: str,
        view_id: str,
        share_id: str,
        body: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        关闭分享视图。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        share_id（string/required）：分享链接 ID
        body（object/optional）：可传入要求关闭原因等字段；无需附加则传空对象
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_close_view
        """
        return self._invoke('dbsheet.share_close_view', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'share_id': share_id,
            'body': body,
        })

    # 查询表单是否可重复提交
    def share_get_repeatable(
        self,
        *,
        sheet_name: str,
        view_id: str,
        share_id: str,
    ) -> Dict[str, Any]:
        """
        查询表单是否可重复提交。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：表单视图 ID
        share_id（string/required）：分享链接 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_get_repeatable
        """
        return self._invoke('dbsheet.share_get_repeatable', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'share_id': share_id,
        })

    # 设置表单是否可重复提交
    def share_set_repeatable(
        self,
        *,
        sheet_name: str,
        view_id: str,
        share_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        设置表单是否可重复提交。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：表单视图 ID
        share_id（string/required）：分享链接 ID
        body（object/required）：JSON 请求体，须含 repeatable（boolean）字段，可与顶层同名字段合并
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_set_repeatable
        """
        return self._invoke('dbsheet.share_set_repeatable', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'share_id': share_id,
            'body': body,
        })

    # 修改分享权限
    def share_update_permission(
        self,
        *,
        sheet_name: str,
        view_id: str,
        share_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        修改分享权限。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        share_id（string/required）：分享链接 ID
        body（object/required）：JSON 请求体，须含 permission、share_to 字段
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.share_update_permission
        """
        return self._invoke('dbsheet.share_update_permission', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'share_id': share_id,
            'body': body,
        })

    # 禁用父子关系（仅前端）
    def parent_disable(
        self,
        *,
        sheet_name: str,
        body: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        禁用父子关系（仅前端）。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        body（object/optional）：JSON 请求体，补充附加参数；无需附加则传空对象
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.parent_disable
        """
        return self._invoke('dbsheet.parent_disable', {
            "sheet_name": sheet_name,
            'body': body,
        })

    # 启用父子关系（仅前端）
    def parent_enable(
        self,
        *,
        sheet_name: str,
        body: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        启用父子关系（仅前端）。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        body（object/optional）：JSON 请求体，补充附加参数；无需附加则传空对象
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.parent_enable
        """
        return self._invoke('dbsheet.parent_enable', {
            "sheet_name": sheet_name,
            'body': body,
        })

    # 查询父子关系是否禁用
    def parent_status(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        查询父子关系是否禁用。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.parent_status
        """
        return self._invoke('dbsheet.parent_status', {
            "sheet_name": sheet_name,})

    # 绑定父子记录
    def parent_bind_children(
        self,
        *,
        sheet_name: str,
        parent_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        绑定父子记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        parent_id（string/required）：父记录 ID
        body（object/required）：JSON 请求体；根级须含 child_ids
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.parent_bind_children
        """
        return self._invoke('dbsheet.parent_bind_children', {
            "sheet_name": sheet_name,
            'parent_id': parent_id,
            'body': body,
        })

    # 查询子记录列表
    def parent_list_children(
        self,
        *,
        sheet_name: str,
        parent_id: str,
    ) -> Dict[str, Any]:
        """
        查询子记录列表。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        parent_id（string/required）：父记录 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.parent_list_children
        """
        return self._invoke('dbsheet.parent_list_children', {
            "sheet_name": sheet_name,
            'parent_id': parent_id,
        })

    # 解绑父子记录
    def parent_unbind_children(
        self,
        *,
        sheet_name: str,
        parent_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        解绑父子记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        parent_id（string/required）：父记录 ID
        body（object/required）：JSON 请求体；根级须含 child_ids
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.parent_unbind_children
        """
        return self._invoke('dbsheet.parent_unbind_children', {
            "sheet_name": sheet_name,
            'parent_id': parent_id,
            'body': body,
        })

    # 列出表单问题
    def form_list_fields(
        self,
        *,
        sheet_name: str,
        view_id: str,
    ) -> Dict[str, Any]:
        """
        列出表单问题。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：表单视图 ID（非 Grid 等）
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.form_list_fields
        """
        return self._invoke('dbsheet.form_list_fields', {
            "sheet_name": sheet_name,
            'view_id': view_id,
        })

    # 更新表单问题
    def form_update_field(
        self,
        *,
        sheet_name: str,
        view_id: str,
        field_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新表单问题。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：表单视图 ID
        field_id（string/required）：表单字段 ID
        body（object/required）：须含 field 对象
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.form_update_field
        """
        return self._invoke('dbsheet.form_update_field', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'field_id': field_id,
            'body': body,
        })

    # 获取表单元数据
    def form_get_meta(
        self,
        *,
        sheet_name: str,
        view_id: str,
    ) -> Dict[str, Any]:
        """
        获取表单元数据。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：表单视图 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.form_get_meta
        """
        return self._invoke('dbsheet.form_get_meta', {
            "sheet_name": sheet_name,
            'view_id': view_id,
        })

    # 更新表单元数据
    def form_update_meta(
        self,
        *,
        sheet_name: str,
        view_id: str,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新表单元数据。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：表单视图 ID
        body（object/required）：JSON 请求体，包含表单视图描述与名称
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.form_update_meta
        """
        return self._invoke('dbsheet.form_update_meta', {
            "sheet_name": sheet_name,
            'view_id': view_id,
            'body': body,
        })

    # 复制仪表盘
    def dashboard_copy(
        self,
        *,
        dashboard_id: int,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        复制仪表盘。
        
        输入参数：
        dashboard_id（integer/required）：源仪表盘 ID
        body（object/required）：JSON 请求体，须含 name（新仪表盘名称）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_copy
        """
        return self._invoke('dbsheet.dashboard_copy', {
            'dashboard_id': dashboard_id,
            'body': body,
        })

    # 列出仪表盘
    def dashboard_list(
        self,
    ) -> Dict[str, Any]:
        """
        列出仪表盘。
        
        输入参数：
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_list
        """
        return self._invoke('dbsheet.dashboard_list', {})

    # 创建仪表盘
    def dashboard_create(
        self,
        *,
        name: str,
        description: str = _UNSET,
        icon: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        创建仪表盘。
        
        输入参数：
        name（string/required）：仪表盘名称
        description（string/optional）：仪表盘说明
        icon（string/optional）：图标（emoji）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_create
        """
        return self._invoke('dbsheet.dashboard_create', {
            'name': name,
            'description': description,
            'icon': icon,
        })

    # 批量创建工作表
    def sheet_batch_create(
        self,
        *,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        批量创建工作表。
        
        输入参数：
        body（object/required）：JSON 请求体，须含 sheets 数组，数组元素描述待建数据表
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.sheet_batch_create
        """
        return self._invoke('dbsheet.sheet_batch_create', {
            'body': body,
        })

    # 更新仪表盘
    def dashboard_update(
        self,
        *,
        dashboard_id: int,
        name: str = _UNSET,
        description: str = _UNSET,
        icon: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        更新仪表盘。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID（detail.sheet.id，非数据表 sheet_id）
        name（string/optional）：新名称
        description（string/optional）：新说明
        icon（string/optional）：图标（emoji）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_update
        """
        return self._invoke('dbsheet.dashboard_update', {
            'dashboard_id': dashboard_id,
            'name': name,
            'description': description,
            'icon': icon,
        })

    # 批量删除工作表
    def sheet_batch_delete(
        self,
        *,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        批量删除工作表。
        
        输入参数：
        body（object/required）：JSON 请求体，须含 sheet_ids 字段，数组元素为待删除数据表 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.sheet_batch_delete
        """
        return self._invoke('dbsheet.sheet_batch_delete', {
            'body': body,
        })

    # 删除仪表盘
    def dashboard_delete(
        self,
        *,
        dashboard_id: int,
    ) -> Dict[str, Any]:
        """
        删除仪表盘。
        
        输入参数：
        dashboard_id（integer/required）：要删除的仪表盘 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_delete
        """
        return self._invoke('dbsheet.dashboard_delete', {
            'dashboard_id': dashboard_id,
        })

    # 列出视图
    def views_list(
        self,
        *,
        sheet_name: str,
    ) -> Dict[str, Any]:
        """
        列出视图。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.views_list
        """
        return self._invoke('dbsheet.views_list', {
            "sheet_name": sheet_name,})

    # 清空仪表盘图表
    def dashboard_clear(
        self,
        *,
        dashboard_id: int,
    ) -> Dict[str, Any]:
        """
        清空仪表盘图表。
        
        输入参数：
        dashboard_id（integer/required）：要清空的仪表盘 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_clear
        """
        return self._invoke('dbsheet.dashboard_clear', {
            'dashboard_id': dashboard_id,
        })

    # 获取单个视图
    def views_get(
        self,
        *,
        sheet_name: str,
        view_id: str,
    ) -> Dict[str, Any]:
        """
        获取单个视图。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        view_id（string/required）：视图 ID
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.views_get
        """
        return self._invoke('dbsheet.views_get', {
            "sheet_name": sheet_name,
            'view_id': view_id,
        })

    # 列出仪表盘部件
    def dashboard_component_list(
        self,
        *,
        dashboard_id: int,
    ) -> Dict[str, Any]:
        """
        列出仪表盘部件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_component_list
        """
        return self._invoke('dbsheet.dashboard_component_list', {
            'dashboard_id': dashboard_id,
        })

    # 查询仪表盘部件
    def dashboard_web_extension_list(
        self,
        *,
        dashboard_id: int,
    ) -> Dict[str, Any]:
        """
        查询仪表盘部件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_web_extension_list
        """
        return self._invoke('dbsheet.dashboard_web_extension_list', {
            'dashboard_id': dashboard_id,
        })

    # 列举记录
    def records_list(
        self,
        *,
        sheet_name: str,
        body: Dict[str, Any] = _UNSET,
        fields: List[Any],
        filter: Dict[str, Any] = _UNSET,
        max_records: int = _UNSET,
        page_size: int = _UNSET,
        page_token: str = _UNSET,
        prefer_id: bool = _UNSET,
        show_fields_info: bool = _UNSET,
        show_record_extra_info: bool = _UNSET,
        text_value: str = _UNSET,
        view_id: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        列举记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        body（object/optional）：可选整包请求体；与顶层字段混用时同键以顶层为准
        fields（array/required）：指定所返回记录中的字段信息，若不填写则默认返回全部字段。prefer_id=true 时须用字段 id，否则用字段名
        filter（object/optional）：筛选条件
        max_records（integer/optional）：最多返回前 max_records 条，若不填写则默认返回全部记录
        page_size（integer/optional）：分页获取记录时的每页大小，默认 100，取值范围 1-1000
        page_token（string/optional）：分页起始位置。当存在分页且未查询到最后一页或 max_records 记录时，返回值会包含 page_token
        prefer_id（boolean/optional）：使用 id 来标识字段和选项。为 true 时，参数内全部的 field、fields 参数均按照 id 做解析
        show_fields_info（boolean/optional）：是否返回一个 fields 结构体，展示字段信息（类似 Base Schema 中的 fields）
        show_record_extra_info（boolean/optional）：是否返回创建者、创建时间、最后修改者、最后修改时间信息（与是否有对应字段无关）
        text_value（string/optional）：返回值类型，不填默认为 original。可选：original（原始值）、text（文本值）、compound（原始值和文本值）
        view_id（string/optional）：指定视图 id。填写后从该视图获取用户所见记录；不填则从工作表获取记录
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.records_list
        """
        return self._invoke('dbsheet.records_list', {
            "sheet_name": sheet_name,
            'body': body,
            'fields': fields,
            'filter': filter,
            'max_records': max_records,
            'page_size': page_size,
            'page_token': page_token,
            'prefer_id': prefer_id,
            'show_fields_info': show_fields_info,
            'show_record_extra_info': show_record_extra_info,
            'text_value': text_value,
            'view_id': view_id,
        })

    # 创建仪表盘组件
    def dashboard_component_create(
        self,
        *,
        dashboard_id: int,
        web_extension_type: str = _UNSET,
        data_source_type: str = _UNSET,
        statistics_module_setting: Dict[str, Any] = _UNSET,
        chart_info: Dict[str, Any] = _UNSET,
        property_modify_list: List[Any] = _UNSET,
        plugin_config: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        创建仪表盘组件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        web_extension_type（string/optional）：部件类型，图表类组件固定 DbDataSource (default: DbDataSource)
        data_source_type（string/optional）：数据源类型，数据源为数据表时固定 dbTable (default: dbTable)
        statistics_module_setting（object/optional）：统计配置（附录 A：维度/分组/统计字段/筛选/显示范围）
        chart_info（object/optional）：图表前端属性（附录 B）：type/name/layout/showLabel/showLegend/pieType/stackType/lineEffect/colors；自动包装为 chart-info property
        property_modify_list（array/optional）：高级：前端属性整包 [{key, value}]，value 为 JSON 字符串；与 chart_info 二选一
        plugin_config（object/optional）：插件类组件配置（预留；插件组件暂不支持）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_component_create
        """
        return self._invoke('dbsheet.dashboard_component_create', {
            'dashboard_id': dashboard_id,
            'web_extension_type': web_extension_type,
            'data_source_type': data_source_type,
            'statistics_module_setting': statistics_module_setting,
            'chart_info': chart_info,
            'property_modify_list': property_modify_list,
            'plugin_config': plugin_config,
        })

    # 创建仪表盘部件
    def dashboard_web_extension_create(
        self,
        *,
        dashboard_id: int,
        web_extension_type: str,
        body: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        创建仪表盘部件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        web_extension_type（string/required）：部件类型：DbDataSource（图表）、DbPlugin、DbView（表格视图）
        body（object/optional）：JSON 请求体，部件详细配置
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_web_extension_create
        """
        return self._invoke('dbsheet.dashboard_web_extension_create', {
            'dashboard_id': dashboard_id,
            'web_extension_type': web_extension_type,
            'body': body,
        })

    # 检索多条记录
    def records_search(
        self,
        *,
        sheet_name: str,
        body: Dict[str, Any] = _UNSET,
        records: List[Any],
        prefer_id: bool = _UNSET,
        show_fields_info: bool = _UNSET,
        show_record_extra_info: bool = _UNSET,
        text_value: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        检索多条记录。

        sheet_name：本次操作的表名，必填。
        
        输入参数：
        body（object/optional）：可选整包请求体；与顶层字段混用时同键以顶层为准
        records（array/required）：⚠️ 记录 ID 列表（字符串数组，如 `["rec123"]`），不可传布尔值、对象或字符串
        prefer_id（boolean/optional）：是否使用字段 / 选项 ID 而不是字段 / 选项名来标识
        show_fields_info（boolean/optional）：是否返回 fields 结构体展示字段信息。为 true 时，若指定了 fields 则返回指定字段；未指定 fields 时，根据是否指定 view_id 决定返回视图可见字段或全部字段
        show_record_extra_info（boolean/optional）：是否返回创建者、创建时间、最后修改者、最后修改时间信息（与是否有对应字段无关）
        text_value（string/optional）：返回值类型，不填默认为 original。可选：original（原始值）、text（文本值）、compound（原始值和文本值）
        
        文档使用初始化的 url；数据表由本次 sheet_name 指定。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.records_search
        """
        return self._invoke('dbsheet.records_search', {
            "sheet_name": sheet_name,
            'body': body,
            'records': records,
            'prefer_id': prefer_id,
            'show_fields_info': show_fields_info,
            'show_record_extra_info': show_record_extra_info,
            'text_value': text_value,
        })

    # 更新仪表盘组件
    def dashboard_component_update(
        self,
        *,
        dashboard_id: int,
        web_extension_key: str,
        statistics_module_setting: Dict[str, Any] = _UNSET,
        chart_info: Dict[str, Any] = _UNSET,
        property_modify_list: List[Any] = _UNSET,
        plugin_config: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        更新仪表盘组件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        web_extension_key（string/required）：组件 key（{GUID}）
        statistics_module_setting（object/optional）：统计配置（字段同 create，见该工具附录 A）。更新专用字段：statisticSettingChangeList[{oldFldId,newFldId,statisticOptions}]、statisticSettingRemoveList[{fieldId}]、filterCriteriasRemoveList[{fieldId}]、clearFilter:true 清空筛选、filtersOp:"And"|"Or"。⚠️ filterCriteriasAddList / statisticSettingAddList 是**追加**语义（不替换），改条件前必须先 clearFilter 或 RemoveList，否则条件累积、互相 AND 成空结果。不传时保持原值（合并语义）
        chart_info（object/optional）：图表前端属性（同 create 附录 B）；会自动包装成 `chart-info` 属性，与 property_modify_list 二选一
        property_modify_list（array/optional）：前端属性通道：[{key, value}]。`key` 用**存储键**（chart-info / allLabelStyle / legendStyle / yAxisStyle / ext-base-name / cardBgColor 等），`value` 一律为字符串（对象/数组写 JSON 串，需转义）。一次可传多个；key 对照表见 param_detail
        plugin_config（object/optional）：插件类组件配置（预留）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_component_update
        """
        return self._invoke('dbsheet.dashboard_component_update', {
            'dashboard_id': dashboard_id,
            'web_extension_key': web_extension_key,
            'statistics_module_setting': statistics_module_setting,
            'chart_info': chart_info,
            'property_modify_list': property_modify_list,
            'plugin_config': plugin_config,
        })

    # 更新仪表盘部件
    def dashboard_web_extension_update(
        self,
        *,
        dashboard_id: int,
        web_extension_key: str,
        body: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        更新仪表盘部件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        web_extension_key（string/required）：部件唯一标识
        body（object/optional）：JSON 请求体，部件详细配置
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_web_extension_update
        """
        return self._invoke('dbsheet.dashboard_web_extension_update', {
            'dashboard_id': dashboard_id,
            'web_extension_key': web_extension_key,
            'body': body,
        })

    # 列举自定义角色
    def permission_list_roles(
        self,
    ) -> Dict[str, Any]:
        """
        列举自定义角色。
        
        输入参数：
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.permission_list_roles
        """
        return self._invoke('dbsheet.permission_list_roles', {})

    # 删除仪表盘组件
    def dashboard_component_delete(
        self,
        *,
        dashboard_id: int,
        web_extension_key: str,
    ) -> Dict[str, Any]:
        """
        删除仪表盘组件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        web_extension_key（string/required）：要删除的组件 key（{GUID}）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_component_delete
        """
        return self._invoke('dbsheet.dashboard_component_delete', {
            'dashboard_id': dashboard_id,
            'web_extension_key': web_extension_key,
        })

    # 删除仪表盘部件
    def dashboard_web_extension_delete(
        self,
        *,
        dashboard_id: int,
        web_extension_key: str,
    ) -> Dict[str, Any]:
        """
        删除仪表盘部件。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        web_extension_key（string/required）：部件唯一标识
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_web_extension_delete
        """
        return self._invoke('dbsheet.dashboard_web_extension_delete', {
            'dashboard_id': dashboard_id,
            'web_extension_key': web_extension_key,
        })

    # 获取异步任务结果
    def permission_query_task(
        self,
        *,
        task_id: str,
    ) -> Dict[str, Any]:
        """
        获取异步任务结果。
        
        输入参数：
        task_id（string/required）：异步任务 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.permission_query_task
        """
        return self._invoke('dbsheet.permission_query_task', {
            'task_id': task_id,
        })

    # 列出仪表盘图表
    def dashboard_chart_list(
        self,
        *,
        dashboard_id: int,
    ) -> Dict[str, Any]:
        """
        列出仪表盘图表。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_chart_list
        """
        return self._invoke('dbsheet.dashboard_chart_list', {
            'dashboard_id': dashboard_id,
        })

    # 新增自定义角色（异步）
    def permission_create_roles_async(
        self,
        *,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        新增自定义角色（异步）。
        
        输入参数：
        body（object/required）：JSON 请求体，包含 content_permission_name、permission_data
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.permission_create_roles_async
        """
        return self._invoke('dbsheet.permission_create_roles_async', {
            'body': body,
        })

    # 查询图表统计数据
    def dashboard_chart_data(
        self,
        *,
        dashboard_id: int,
        chart_ids: List[Any] = _UNSET,
        charts: List[Any] = _UNSET,
        lang: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        查询图表统计数据。
        
        输入参数：
        dashboard_id（integer/required）：仪表盘 ID
        chart_ids（array/optional）：图表 id 字符串数组（便捷入参），如 ["{GUID}"]；与 charts 二选一
        charts（array/optional）：图表请求对象数组 [{id, filter?}]；filter 为**临时**额外筛选（不落盘），格式与 dashboard_component_update 的 filterCriteriasAddList 一致：[{fieldId, criteria:{op, values}}]，日期同样遵守「等于某天」={type:"Date",year,mon,mday}+`Intersected`、「比较/区间」={type:"Text",value:"yyyy/mm/dd"}+比较算子的配对规则（写反会静默 0 命中），动态日期用 {type:"DynamicSimple",dynamicType}；与 chart_ids 二选一，都传时以 charts 为准
        lang（object/optional）：多语言配置 {yes, no, empty, count, unnamedRecord, series}；不传时取数数值不受影响
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.dashboard_chart_data
        """
        return self._invoke('dbsheet.dashboard_chart_data', {
            'dashboard_id': dashboard_id,
            'chart_ids': chart_ids,
            'charts': charts,
            'lang': lang,
        })

    # 更新自定义角色（异步）
    def permission_update_roles_async(
        self,
        *,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新自定义角色（异步）。
        
        输入参数：
        body（object/required）：JSON 请求体，包含 cloud_permission_id、content_permission_name、permission_data
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.permission_update_roles_async
        """
        return self._invoke('dbsheet.permission_update_roles_async', {
            'body': body,
        })

    # 获取完整 Schema（含侧边栏智能文档和富文本字段的 content_id）
    def get_schema_detail(
        self,
    ) -> Dict[str, Any]:
        """
        获取完整 Schema（含侧边栏智能文档和富文本字段的 content_id）。
        
        输入参数：
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.get_schema_detail
        """
        return self._invoke('dbsheet.get_schema_detail', {})

    # 删除自定义角色（异步）
    def permission_delete_roles_async(
        self,
        *,
        body: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        删除自定义角色（异步）。
        
        输入参数：
        body（object/required）：JSON 请求体，包含 cloud_permission_id、replace_cloud_permission_id、replace_permission_type
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.permission_delete_roles_async
        """
        return self._invoke('dbsheet.permission_delete_roles_async', {
            'body': body,
        })

    # 在多维表格文件中新建一个智能文档（FlexPaper sheet）
    def create_innerdoc_flexpaper(
        self,
        *,
        name: str,
        after_sheet_id: int = _UNSET,
        before_sheet_id: int = _UNSET,
    ) -> Dict[str, Any]:
        """
        在多维表格文件中新建一个智能文档（FlexPaper sheet）。
        
        输入参数：
        name（string/required）：智能文档名称
        after_sheet_id（integer/optional）：在指定 sheet 后面创建，不指定默认在最后添加
        before_sheet_id（integer/optional）：在指定 sheet 前面创建，不指定默认在最后添加
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.create_innerdoc_flexpaper
        """
        return self._invoke('dbsheet.create_innerdoc_flexpaper', {
            'name': name,
            'after_sheet_id': after_sheet_id,
            'before_sheet_id': before_sheet_id,
        })

    # 列举成员（内容权限）
    def permission_list_subjects(
        self,
        *,
        cloud_permission_id: int,
        permission_type: str,
        alias_name: str = _UNSET,
        page_token: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        列举成员（内容权限）。
        
        输入参数：
        cloud_permission_id（integer/required）：云权限 ID（query 参数）
        permission_type（string/required）：权限组类型（query 参数），可选值：`system`、`team_custom`、`content_custom`
        alias_name（string/optional）：权限别名（query 参数）；拿不到 permission_id 时可传，可选值：`manageable`、`viewable`、`editable`
        page_token（string/optional）：分页起始位置标识（query 参数），首页可不传，默认每页约 20 条
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.permission_list_subjects
        """
        return self._invoke('dbsheet.permission_list_subjects', {
            'cloud_permission_id': cloud_permission_id,
            'permission_type': permission_type,
            'alias_name': alias_name,
            'page_token': page_token,
        })

    # 创建侧边栏智能文档/富文本字段内的文档块
    def innerdoc_block_create(
        self,
        *,
        attachment_id: str,
        arg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        创建侧边栏智能文档/富文本字段内的文档块。
        
        输入参数：
        attachment_id（string/required）：AP 附件 ID。侧边栏智能文档：取自 `dbsheet.get_schema_detail` 返回该 sheet 的 `content_id`（新建可用 `dbsheet.create_innerdoc_flexpaper`，其返回的 `content_id` 即 attachment_id）；富文本字段（Note 类型）：取自 `dbsheet.list_records` 返回的该字段值中的 `fileId`
        arg（object/required）：创建块参数 JSON 对象，须同时含 `blockId` / `index` / `content` 三个字段（`blockId` 固定为 `"doc"`，`index` 从 1 开始，`content` 为非空块数组）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_create
        """
        return self._invoke('dbsheet.innerdoc_block_create', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 查询侧边栏智能文档/富文本字段内的单个文档块
    def innerdoc_block_query(
        self,
        *,
        attachment_id: str,
        arg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        查询侧边栏智能文档/富文本字段内的单个文档块。
        
        输入参数：
        attachment_id（string/required）：侧边栏智能文档或富文本字段的 attachment_id。侧边栏智能文档取自 `get_schema_detail` 返回的 `content_id`；富文本字段（Note 类型）取自 `list_records` 返回的该字段值中的 `fileId`
        arg（object/required）：`arg` 传入 JSON 对象即可。
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_query
        """
        return self._invoke('dbsheet.innerdoc_block_query', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 批量查询侧边栏智能文档/富文本字段内的文档块列表
    def innerdoc_block_list(
        self,
        *,
        attachment_id: str,
        arg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        批量查询侧边栏智能文档/富文本字段内的文档块列表。
        
        输入参数：
        attachment_id（string/required）：侧边栏智能文档或富文本字段的 attachment_id。侧边栏智能文档取自 `get_schema_detail` 返回的 `content_id`；富文本字段（Note 类型）取自 `list_records` 返回的该字段值中的 `fileId`
        arg（object/required）：须含 `type`（`"doc"`）与 `blockIds` 数组。两种用法：`["doc"]` 返回全部子块；传具体 block ID 列表（如 `["goRBQVwVWlmP","ZNcSqRriGtKV"]`）只返回指定块。不可传空对象 `{}`。`arg` 传入 JSON 对象即可。
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_list
        """
        return self._invoke('dbsheet.innerdoc_block_list', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 更新侧边栏智能文档/富文本字段内的单个文档块
    def innerdoc_block_update(
        self,
        *,
        attachment_id: str,
        arg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新侧边栏智能文档/富文本字段内的单个文档块。
        
        输入参数：
        attachment_id（string/required）：AP 附件 ID。侧边栏智能文档：取自 `dbsheet.get_schema_detail` 返回该 sheet 的 `content_id`（新建可用 `dbsheet.create_innerdoc_flexpaper`，其返回的 `content_id` 即 attachment_id）；富文本字段（Note 类型）：取自 `dbsheet.list_records` 返回的该字段值中的 `fileId`
        arg（object/required）：更新参数 JSON 对象，须同时含 `operation` 与 `blockId`（其余字段由 `operation` 决定）
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_update
        """
        return self._invoke('dbsheet.innerdoc_block_update', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 批量更新侧边栏智能文档/富文本字段内的多个文档块
    def innerdoc_block_batch_update(
        self,
        *,
        attachment_id: str,
        arg: List[Any],
    ) -> Dict[str, Any]:
        """
        批量更新侧边栏智能文档/富文本字段内的多个文档块。
        
        输入参数：
        attachment_id（string/required）：侧边栏智能文档或富文本字段的 attachment_id。侧边栏智能文档取自 `get_schema_detail` 返回的 `content_id`；富文本字段（Note 类型）取自 `list_records` 返回的该字段值中的 `fileId`
        arg（array/required）：`arg` 传入 JSON 对象即可。
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_batch_update
        """
        return self._invoke('dbsheet.innerdoc_block_batch_update', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 删除侧边栏智能文档/富文本字段内的单个文档块
    def innerdoc_block_delete(
        self,
        *,
        attachment_id: str,
        arg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        删除侧边栏智能文档/富文本字段内的单个文档块。
        
        输入参数：
        attachment_id（string/required）：侧边栏智能文档或富文本字段的 attachment_id。侧边栏智能文档取自 `get_schema_detail` 返回的 `content_id`；富文本字段（Note 类型）取自 `list_records` 返回的该字段值中的 `fileId`
        arg（object/required）：`arg` 传入 JSON 对象即可。
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_delete
        """
        return self._invoke('dbsheet.innerdoc_block_delete', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 批量删除侧边栏智能文档/富文本字段内的多个文档块
    def innerdoc_block_batch_delete(
        self,
        *,
        attachment_id: str,
        arg: List[Any],
    ) -> Dict[str, Any]:
        """
        批量删除侧边栏智能文档/富文本字段内的多个文档块。
        
        输入参数：
        attachment_id（string/required）：侧边栏智能文档或富文本字段的 attachment_id。侧边栏智能文档取自 `get_schema_detail` 返回的 `content_id`；富文本字段（Note 类型）取自 `list_records` 返回的该字段值中的 `fileId`
        arg（array/required）：`arg` 传入 JSON 对象即可。
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_batch_delete
        """
        return self._invoke('dbsheet.innerdoc_block_batch_delete', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 将 HTML/Markdown 转换为侧边栏智能文档/富文本字段内的文档块结构
    def innerdoc_block_convert(
        self,
        *,
        attachment_id: str,
        arg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        将 HTML/Markdown 转换为侧边栏智能文档/富文本字段内的文档块结构。
        
        输入参数：
        attachment_id（string/required）：侧边栏智能文档或富文本字段的 attachment_id。侧边栏智能文档取自 `get_schema_detail` 返回的 `content_id`；富文本字段（Note 类型）取自 `list_records` 返回的该字段值中的 `fileId`
        arg（object/required）：format 仅支持 html、markdown；content 最大长度 10485760。
        
        文档使用初始化的 url。

        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：dbsheet.innerdoc_block_convert
        """
        return self._invoke('dbsheet.innerdoc_block_convert', {
            'attachment_id': attachment_id,
            'arg': arg,
        })

    # 新建空白在线文档
    def create_empty_file(
        self,
        *,
        drive_id: str = _UNSET,
        parent_id: str = _UNSET,
        name: str,
        file_extension: str,
        on_name_conflict: str = _UNSET,
        parent_path: List[str] = _UNSET,
    ) -> Dict[str, Any]:
        """
        新建空白在线文档。
        
        输入参数：
        drive_id（string/optional）：目标云盘 ID。不传则使用个人云盘
        parent_id（string/optional）：父文件夹 ID，根目录为 "0"。"0" 是某个盘的根，不是个人盘根；不传则使用个人云盘根
        name（string/required）：文件名，如 `周报` / `合作协议`；不得包含后缀，文档类型由 `file_extension` 指定
        file_extension（string/required）：文档扩展名。可选 doc/docx/otl/dbt/xlsx/xls/ksheet/pptx/ppt。与 name 一并填写，用于明确文档类型
        on_name_conflict（string/optional）：文件名冲突处理方式 [fail|rename|overwrite|replace] (default: rename)
        parent_path（array[string]/optional）：相对路径（每段为文件目录名，非 ID），不存在则自动创建
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：create_empty_file
        """
        return self._invoke('create_empty_file', {
            'drive_id': drive_id,
            'parent_id': parent_id,
            'name': name,
            'file_extension': file_extension,
            'on_name_conflict': on_name_conflict,
            'parent_path': parent_path,
        })

    # 新建并写入内容
    def create_file_with_content(
        self,
        *,
        name: str,
        file_extension: str,
        content: str = _UNSET,
        rangeData: List[Dict[str, Any]] = _UNSET,
        fields: List[Dict[str, Any]] = _UNSET,
        records: List[Dict[str, Any]] = _UNSET,
        sheet_name: str = _UNSET,
        drive_id: str = _UNSET,
        parent_id: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        新建并写入内容。
        
        输入参数：
        name（string/required）：文件名，如 `周报` / `合作协议`；文档类型由 `file_extension` 指定
        file_extension（string/required）：文档扩展名。可选 otl/docx/md/pdf/xls/xlsx/ksheet/dbt。与 name 一并填写，用于明确文档类型
        content（string/optional）：格式为 otl/docx/md/pdf 时必填（Markdown 正文）。UTF-8 文本，不得为文件二进制；单次 content 有字符上限（服务端校验，失败 message 含具体值）
        rangeData（array[object]/optional）：格式为 xls / xlsx / ksheet 时需要填入单表单元格数据；项数 ≤ 500；子字段见下
        fields（array[object]/optional）：格式为 dbt 时需要自定义列；字段类型见 `references/dbsheet/field.md`
        records（array[object]/optional）：格式为 dbt 时需要填入批量新建记录，条数 ≤ 500
        sheet_name（string/optional）：格式为 xls / xlsx / ksheet / dbt 时设置目标工作表名称（非 sheet_id）；不传则写入首张表（可有 warnings）
        drive_id（string/optional）：目标云盘 ID。不传则使用个人云盘
        parent_id（string/optional）：父文件夹 ID，根目录为 "0"。"0" 是某个盘的根，不是个人盘根；不传则使用个人云盘根
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：create_file_with_content
        """
        return self._invoke('create_file_with_content', {
            'name': name,
            'file_extension': file_extension,
            'content': content,
            'rangeData': rangeData,
            'fields': fields,
            'records': records,
            'sheet_name': sheet_name,
            'drive_id': drive_id,
            'parent_id': parent_id,
        })

    # 向已有文档上传附件，支持 URL 或 Base64
    def upload_attachment(
        self,
        *,
        filename: str,
        url: str = _UNSET,
        content_base64: str = _UNSET,
        content_type: str = _UNSET,
        source_type: str = _UNSET,
        source: str = _UNSET,
    ) -> Dict[str, Any]:
        """
        向已有文档上传附件，支持 URL 或 Base64。
        
        输入参数：
        filename（string/required）：附件名
        url（string/one-of）：远程附件 URL，条件必填。与 content_base64 二选一
        content_base64（string/one-of）：本地附件内容的 Base64 编码，条件必填。与 url 二选一
        content_type（string/optional）：附件 MIME 类型，可选；content_base64 模式下不传则默认 application/octet-stream。**不保证生效，请勿用它纠正多维表附件字段的 type**（如 .doc 仍返回 application/octet-stream）
        source_type（string/optional）：上传内容类型，可选
        source（string/optional）：来源标记，可选；如 processon
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：upload_attachment
        """
        return self._invoke('upload_attachment', {
            'filename': filename,
            'url': url,
            'content_base64': content_base64,
            'content_type': content_type,
            'source_type': source_type,
            'source': source,
        })

    # 获取文件（夹）详细信息
    def get_file_info(
        self,
        *,
        with_permission: bool = _UNSET,
        with_ext_attrs: bool = _UNSET,
        with_drive: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        获取文件（夹）详细信息。
        
        输入参数：
        with_permission（boolean/optional）：是否返回文件操作权限。默认 false（响应不含 permission 字段）；需要判断可否重命名/分享等操作权限时显式传 true
        with_ext_attrs（boolean/optional）：是否返回文件扩展属性
        with_drive（boolean/optional）：是否返回文件所在 drive 信息
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：get_file_info
        """
        return self._invoke('get_file_info', {
            'with_permission': with_permission,
            'with_ext_attrs': with_ext_attrs,
            'with_drive': with_drive,
        })

    # 读取文档内容为 Markdown/纯文本/结构化数据
    def read_file(
        self,
        *,
        sheet_name: Optional[str] = None,
        task_id: str = _UNSET,
        format: str = _UNSET,
        enable_upload_medias: bool = _UNSET,
        sheet_range: Dict[str, Any] = _UNSET,
    ) -> Dict[str, Any]:
        """
        读取文档内容为 Markdown/纯文本/结构化数据。

        sheet_name：可选表名，None 表示查询全文档。
        
        输入参数：
        task_id（string/optional）：任务 ID；返回 `status=pending` 时提供，下次请求须携带该 `task_id` 和原读取参数。
        format（string/optional）：文档内容目标格式。可选值：`markdown` / `plain`（纯文本）/ `kdc`（结构化表示）。txt 默认 plain、可选 markdown/plain；md 默认 markdown、可选 markdown/plain/kdc；csv 默认 markdown、可选 markdown/kdc，不支持 plain；docx/doc/pdf/wps/otl（markdown|plain|kdc）；ppt/pptx（markdown|kdc）；xlsx/xls/et 传选区走 sheet_range，dbt 传选表走 dbsheet_records
        enable_upload_medias（boolean/optional）：【文档类 docx/pdf/wps/doc/ppt/pptx/otl】是否将正文内图片等附件转为可下载 URL，默认为true；为true时抽取结果中附件会返回有效期内可下载的 URL。markdown / kdc 抽取路径生效
        sheet_range（object/optional）：【表格类】读取区域，0-based，起止均含；传入则走选区（默认首屏区域）；不传且 sheet_name/sheet_id 不传则 xlsx/xls/et 走 markdown
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：read_file
        """
        return self._invoke('read_file', {
            "sheet_name": sheet_name,
            'task_id': task_id,
            'format': format,
            'enable_upload_medias': enable_upload_medias,
            'sheet_range': sheet_range,
        })

    # 按关键词搜索云文档（文件/文件夹）
    def search_files(
        self,
        *,
        keyword: str = _UNSET,
        type: str = _UNSET,
        page_size: int,
        page_token: str = _UNSET,
        file_type: str = _UNSET,
        file_exts: List[Any] = _UNSET,
        drive_ids: List[Any] = _UNSET,
        parent_ids: List[Any] = _UNSET,
        creator_ids: List[Any] = _UNSET,
        modifier_ids: List[Any] = _UNSET,
        sharer_ids: List[Any] = _UNSET,
        receiver_ids: List[Any] = _UNSET,
        time_type: str = _UNSET,
        start_time: int = _UNSET,
        end_time: int = _UNSET,
        with_permission: bool = _UNSET,
        with_link: bool = _UNSET,
        with_total: bool = _UNSET,
        with_drive: bool = _UNSET,
        order: str = _UNSET,
        order_by: str = _UNSET,
        scope: List[Any] = _UNSET,
        channels: List[Any] = _UNSET,
        device_ids: List[Any] = _UNSET,
        exclude_channels: List[Any] = _UNSET,
        exclude_file_exts: List[Any] = _UNSET,
        filter_user_id: int = _UNSET,
        file_ext_groups: List[Any] = _UNSET,
        search_operator_name: bool = _UNSET,
    ) -> Dict[str, Any]:
        """
        按关键词搜索云文档（文件/文件夹）。
        
        输入参数：
        keyword（string/optional）：搜索关键字
        type（string/optional）：搜索维度，默认 all（全局搜索）。
        file_name 仅搜文件名，content 仅搜文件内容，all 文件名+内容。
        筛选文件夹/文件类型请用 file_type，勿将 folder/file 填入 type。
        [file_name|content|all] (default: all)
        page_size（integer/required）：每页条数；建议 100；范围 0–500（含 0），传 0 表示按 50；单次搜索最多只能取到前 500 条，分页时「已取条数 + page_size」不得超过 500；需要更多结果请收窄关键词或加过滤条件后分段搜索
        page_token（string/optional）：翻页 token
        file_type（string/optional）：资源类型筛选，不限制时省略；docx / xlsx 等文件格式使用 file_exts [folder|file]
        file_exts（array/optional）：按文件后缀筛选，使用字符串数组，如 ["docx"] 或 ["xlsx", "xls"]；不要把扩展名填入 type 或 file_type。
        drive_ids（array/optional）：搜索云盘 ID列表
        parent_ids（array/optional）：搜索目录列表
        creator_ids（array/optional）：创建者 ID 列表。公网只支持选择是否自己创建的文件
        modifier_ids（array/optional）：编辑者 ID 列表
        sharer_ids（array/optional）：分享者 ID 列表
        receiver_ids（array/optional）：接收者 ID 列表
        time_type（string/optional）：时间范围类型 [ctime|mtime|otime|stime]
        start_time（integer/optional）：最小时间
        end_time（integer/optional）：最大时间
        with_permission（boolean/optional）：是否返回文件操作权限
        with_link（boolean/optional）：是否返回文件分享信息
        with_total（boolean/optional）：是否返回搜索到的总条数
        with_drive（boolean/optional）：是否返回云盘信息
        order（string/optional）：排序方式 [desc|asc]
        order_by（string/optional）：排序字段 [ctime|mtime]
        scope（array/optional）：搜索范围。可选值：`all` / `share_by_me` / `share_to_me` / `latest` / `personal_drive` / `group_drive` / `recycle` / `customize` / `latest_opened` / `latest_edited`
        channels（array/optional）：渠道信息
        device_ids（array/optional）：设备 ID 列表
        exclude_channels（array/optional）：排除渠道信息
        exclude_file_exts（array/optional）：排除文件后缀
        filter_user_id（integer/optional）：创建者分享者过滤
        file_ext_groups（array/optional）：文件分组后缀
        search_operator_name（boolean/optional）：是否搜索文件的创建者或分享者
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：search_files
        """
        return self._invoke('search_files', {
            'keyword': keyword,
            'type': type,
            'page_size': page_size,
            'page_token': page_token,
            'file_type': file_type,
            'file_exts': file_exts,
            'drive_ids': drive_ids,
            'parent_ids': parent_ids,
            'creator_ids': creator_ids,
            'modifier_ids': modifier_ids,
            'sharer_ids': sharer_ids,
            'receiver_ids': receiver_ids,
            'time_type': time_type,
            'start_time': start_time,
            'end_time': end_time,
            'with_permission': with_permission,
            'with_link': with_link,
            'with_total': with_total,
            'with_drive': with_drive,
            'order': order,
            'order_by': order_by,
            'scope': scope,
            'channels': channels,
            'device_ids': device_ids,
            'exclude_channels': exclude_channels,
            'exclude_file_exts': exclude_file_exts,
            'filter_user_id': filter_user_id,
            'file_ext_groups': file_ext_groups,
            'search_operator_name': search_operator_name,
        })

    # 获取文件的云文档在线访问链接
    def get_file_link(
        self,
    ) -> Dict[str, Any]:
        """
        获取文件的云文档在线访问链接。
        
        输入参数：
        
        返回：完整 HTTP JSON 响应；不会自动提取 data 或自动翻页。
        API Command：get_file_link
        """
        return self._invoke('get_file_link', {})




# 命令参数校验元数据；格式为 (参数名, 类型, 必填状态)，运行时无需额外 JSON 文件。
_PARAMETER_DEFINITIONS = {
    'dbsheet.get_schema': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'optional'), ('reserve_no_permission_sheet', 'boolean', 'optional'), ('show_very_hidden', 'boolean', 'optional'), ('include_all_record_ids', 'boolean', 'optional')],
    'dbsheet.create_sheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('name', 'string', 'required'), ('sync_type', 'string', 'optional'), ('after_sheet_id', 'integer', 'optional'), ('before_sheet_id', 'integer', 'optional'), ('views', 'array', 'required'), ('fields', 'array', 'required')],
    'dbsheet.update_sheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('name', 'string', 'optional'), ('prefer_id', 'boolean', 'optional'), ('primary_field', 'string', 'optional')],
    'dbsheet.delete_sheet': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required')],
    'dbsheet.create_view': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('name', 'string', 'required'), ('type', 'string', 'required'), ('prefer_id', 'boolean', 'optional'), ('group_field', 'string', 'optional')],
    'dbsheet.update_view': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('name', 'string', 'optional'), ('prefer_id', 'boolean', 'optional'), ('order_fields', 'array', 'optional'), ('fields_attribute', 'array', 'optional'), ('height', 'integer', 'optional'), ('widths', 'array', 'optional')],
    'dbsheet.delete_view': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required')],
    'dbsheet.create_fields': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('fields', 'array', 'required'), ('prefer_id', 'boolean', 'optional')],
    'dbsheet.update_fields': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('fields', 'array', 'required'), ('prefer_id', 'boolean', 'optional'), ('omit_failure', 'boolean', 'optional')],
    'dbsheet.delete_fields': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('fields', 'array', 'required')],
    'dbsheet.create_records': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('records', 'array[object]', 'required'), ('prefer_id', 'boolean', 'optional'), ('value_prefer_id', 'boolean', 'optional'), ('omit_failure', 'boolean', 'optional'), ('text_value', 'string', 'optional'), ('link_value', 'string', 'optional'), ('add_select_item', 'boolean', 'optional')],
    'dbsheet.update_records': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('records', 'array[object]', 'required'), ('prefer_id', 'boolean', 'optional'), ('value_prefer_id', 'boolean', 'optional'), ('omit_failure', 'boolean', 'optional'), ('text_value', 'string', 'optional'), ('link_value', 'string', 'optional'), ('add_select_item', 'boolean', 'optional')],
    'dbsheet.list_records': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('page_size', 'integer', 'optional'), ('offset', 'string', 'optional'), ('view_id', 'string', 'optional'), ('max_records', 'integer', 'optional'), ('fields', 'array', 'optional'), ('filter', 'object', 'optional'), ('prefer_id', 'boolean', 'optional'), ('text_value', 'string', 'optional'), ('link_value', 'string', 'optional'), ('show_record_extra_info', 'boolean', 'optional'), ('show_fields_info', 'boolean', 'optional')],
    'dbsheet.get_record': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('record_id', 'string', 'required'), ('prefer_id', 'boolean', 'optional'), ('text_value', 'string', 'optional'), ('link_value', 'string', 'optional'), ('show_record_extra_info', 'boolean', 'optional'), ('show_fields_info', 'boolean', 'optional')],
    'dbsheet.delete_records': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('records', 'array[object]', 'required'), ('mode', 'string', 'optional'), ('is_batch', 'boolean', 'optional')],
    'dbsheet.list_webhooks': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of')],
    'dbsheet.create_webhook': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('body', 'object', 'required')],
    'dbsheet.delete_webhook': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('hook_id', 'string', 'required'), ('body', 'object', 'optional')],
    'dbsheet.share_open_view': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.share_view_status': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required')],
    'dbsheet.share_get_link_info': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('share_id', 'string', 'required')],
    'dbsheet.share_close_view': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('share_id', 'string', 'required'), ('body', 'object', 'optional')],
    'dbsheet.share_get_repeatable': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('share_id', 'string', 'required')],
    'dbsheet.share_set_repeatable': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('share_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.share_update_permission': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('share_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.parent_disable': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('body', 'object', 'optional')],
    'dbsheet.parent_enable': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('body', 'object', 'optional')],
    'dbsheet.parent_status': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required')],
    'dbsheet.parent_bind_children': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('parent_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.parent_list_children': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('parent_id', 'string', 'required')],
    'dbsheet.parent_unbind_children': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('parent_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.form_list_fields': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required')],
    'dbsheet.form_update_field': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('field_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.form_get_meta': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required')],
    'dbsheet.form_update_meta': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required'), ('body', 'object', 'required')],
    'dbsheet.dashboard_copy': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('body', 'object', 'required')],
    'dbsheet.dashboard_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of')],
    'dbsheet.dashboard_create': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('name', 'string', 'required'), ('description', 'string', 'optional'), ('icon', 'string', 'optional')],
    'dbsheet.sheet_batch_create': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('body', 'object', 'required')],
    'dbsheet.dashboard_update': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('name', 'string', 'optional'), ('description', 'string', 'optional'), ('icon', 'string', 'optional')],
    'dbsheet.sheet_batch_delete': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('body', 'object', 'required')],
    'dbsheet.dashboard_delete': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required')],
    'dbsheet.views_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required')],
    'dbsheet.dashboard_clear': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required')],
    'dbsheet.views_get': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('view_id', 'string', 'required')],
    'dbsheet.dashboard_component_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required')],
    'dbsheet.dashboard_web_extension_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required')],
    'dbsheet.records_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('body', 'object', 'optional'), ('fields', 'array', 'required'), ('filter', 'object', 'optional'), ('max_records', 'integer', 'optional'), ('page_size', 'integer', 'optional'), ('page_token', 'string', 'optional'), ('prefer_id', 'boolean', 'optional'), ('show_fields_info', 'boolean', 'optional'), ('show_record_extra_info', 'boolean', 'optional'), ('text_value', 'string', 'optional'), ('view_id', 'string', 'optional')],
    'dbsheet.dashboard_component_create': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('web_extension_type', 'string', 'optional'), ('data_source_type', 'string', 'optional'), ('statistics_module_setting', 'object', 'optional'), ('chart_info', 'object', 'optional'), ('property_modify_list', 'array', 'optional'), ('plugin_config', 'object', 'optional')],
    'dbsheet.dashboard_web_extension_create': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('web_extension_type', 'string', 'required'), ('body', 'object', 'optional')],
    'dbsheet.records_search': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('sheet_id', 'integer', 'required'), ('body', 'object', 'optional'), ('records', 'array', 'required'), ('prefer_id', 'boolean', 'optional'), ('show_fields_info', 'boolean', 'optional'), ('show_record_extra_info', 'boolean', 'optional'), ('text_value', 'string', 'optional')],
    'dbsheet.dashboard_component_update': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('web_extension_key', 'string', 'required'), ('statistics_module_setting', 'object', 'optional'), ('chart_info', 'object', 'optional'), ('property_modify_list', 'array', 'optional'), ('plugin_config', 'object', 'optional')],
    'dbsheet.dashboard_web_extension_update': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('web_extension_key', 'string', 'required'), ('body', 'object', 'optional')],
    'dbsheet.permission_list_roles': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of')],
    'dbsheet.dashboard_component_delete': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('web_extension_key', 'string', 'required')],
    'dbsheet.dashboard_web_extension_delete': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('web_extension_key', 'string', 'required')],
    'dbsheet.permission_query_task': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('task_id', 'string', 'required')],
    'dbsheet.dashboard_chart_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required')],
    'dbsheet.permission_create_roles_async': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('body', 'object', 'required')],
    'dbsheet.dashboard_chart_data': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('dashboard_id', 'integer', 'required'), ('chart_ids', 'array', 'optional'), ('charts', 'array', 'optional'), ('lang', 'object', 'optional')],
    'dbsheet.permission_update_roles_async': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('body', 'object', 'required')],
    'dbsheet.get_schema_detail': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of')],
    'dbsheet.permission_delete_roles_async': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('body', 'object', 'required')],
    'dbsheet.create_innerdoc_flexpaper': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('name', 'string', 'required'), ('after_sheet_id', 'integer', 'optional'), ('before_sheet_id', 'integer', 'optional')],
    'dbsheet.permission_list_subjects': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('cloud_permission_id', 'integer', 'required'), ('permission_type', 'string', 'required'), ('alias_name', 'string', 'optional'), ('page_token', 'string', 'optional')],
    'dbsheet.innerdoc_block_create': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'object', 'required')],
    'dbsheet.innerdoc_block_query': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'object', 'required')],
    'dbsheet.innerdoc_block_list': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'object', 'required')],
    'dbsheet.innerdoc_block_update': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'object', 'required')],
    'dbsheet.innerdoc_block_batch_update': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'array', 'required')],
    'dbsheet.innerdoc_block_delete': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'object', 'required')],
    'dbsheet.innerdoc_block_batch_delete': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'array', 'required')],
    'dbsheet.innerdoc_block_convert': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('attachment_id', 'string', 'required'), ('arg', 'object', 'required')],
    'create_empty_file': [('drive_id', 'string', 'optional'), ('parent_id', 'string', 'optional'), ('name', 'string', 'required'), ('file_extension', 'string', 'required'), ('on_name_conflict', 'string', 'optional'), ('parent_path', 'array[string]', 'optional')],
    'create_file_with_content': [('name', 'string', 'required'), ('file_extension', 'string', 'required'), ('content', 'string', 'optional'), ('rangeData', 'array[object]', 'optional'), ('fields', 'array[object]', 'optional'), ('records', 'array[object]', 'optional'), ('sheet_name', 'string', 'optional'), ('drive_id', 'string', 'optional'), ('parent_id', 'string', 'optional')],
    'upload_attachment': [('file_id', 'string', 'required'), ('filename', 'string', 'required'), ('url', 'string', 'one-of'), ('content_base64', 'string', 'one-of'), ('content_type', 'string', 'optional'), ('source_type', 'string', 'optional'), ('source', 'string', 'optional')],
    'get_file_info': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('with_permission', 'boolean', 'optional'), ('with_ext_attrs', 'boolean', 'optional'), ('with_drive', 'boolean', 'optional')],
    'read_file': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of'), ('task_id', 'string', 'optional'), ('format', 'string', 'optional'), ('enable_upload_medias', 'boolean', 'optional'), ('sheet_name', 'string', 'optional'), ('sheet_id', 'number', 'optional'), ('sheet_range', 'object', 'optional')],
    'search_files': [('keyword', 'string', 'optional'), ('type', 'string', 'optional'), ('page_size', 'integer', 'required'), ('page_token', 'string', 'optional'), ('file_type', 'string', 'optional'), ('file_exts', 'array', 'optional'), ('drive_ids', 'array', 'optional'), ('parent_ids', 'array', 'optional'), ('creator_ids', 'array', 'optional'), ('modifier_ids', 'array', 'optional'), ('sharer_ids', 'array', 'optional'), ('receiver_ids', 'array', 'optional'), ('time_type', 'string', 'optional'), ('start_time', 'integer', 'optional'), ('end_time', 'integer', 'optional'), ('with_permission', 'boolean', 'optional'), ('with_link', 'boolean', 'optional'), ('with_total', 'boolean', 'optional'), ('with_drive', 'boolean', 'optional'), ('order', 'string', 'optional'), ('order_by', 'string', 'optional'), ('scope', 'array', 'optional'), ('channels', 'array', 'optional'), ('device_ids', 'array', 'optional'), ('exclude_channels', 'array', 'optional'), ('exclude_file_exts', 'array', 'optional'), ('filter_user_id', 'integer', 'optional'), ('file_ext_groups', 'array', 'optional'), ('search_operator_name', 'boolean', 'optional')],
    'get_file_link': [('url', 'string', 'one-of'), ('link_id', 'string', 'one-of'), ('file_id', 'string', 'one-of')],
}
CATALOG = {"tools": {tool: {"parameters": [dict(zip(("name", "type", "requirement"), parameter)) for parameter in parameters]} for tool, parameters in _PARAMETER_DEFINITIONS.items()}}
