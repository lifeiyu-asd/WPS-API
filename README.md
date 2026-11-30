# WPS CLI Python 接口封装

基于金山文档 WPS CLI 的 HTTP 调用协议，将多维表格、在线 Excel 和智能表格操作封装成 Python 客户端。

使用文档分享链接和金山文档 **Skill Token** 初始化，再通过 `sheet_name` 选择每次操作的数据表或工作表。运行时直接使用 `requests` 发送请求，无需安装 CLI。

> 更多接口说明、参数含义和使用信息，请查看[官方文档](https://www.kdocs.cn/l/cam5nixIMarV)。

## 支持的版本

| 目录 | 客户端类 | 适用对象 | 常用功能 |
| --- | --- | --- | --- |
| `wps-cli-dbsheet` | `WPSDBSheetClient` | WPS 多维表格（`.dbt`） | 批量新增、修改、删除记录，条件查询、字段和视图管理 |
| `wps-cli-spreadsheet` | `WPSSheetClient` | 金山文档在线 Excel（`.xlsx`）和智能表格（`.ksheet`） | 区域读取、批量写入、追加行、删除行、筛选、格式和图表 |

每个版本都包含一个可独立使用的主代码文件和一个 `example.py`，函数上方有中文用途注释。

```text
.
├── README.md
├── LICENSE
├── requirements.txt
├── .env.example
├── .gitignore
├── wps-cli-dbsheet/
│   ├── wps_dbsheet_client.py
│   └── example.py
└── wps-cli-spreadsheet/
    ├── wps_sheet_client.py
    └── example.py
```

## 安装与配置

建议使用 Python 3.9 或更高版本。在项目根目录安装依赖：

```powershell
python -m pip install -r requirements.txt
```

复制环境变量模板：

```powershell
Copy-Item .env.example .env
```

编辑项目根目录的 `.env`，填写自己的配置：

```dotenv
TOKEN=你的金山文档SkillToken
DB_URL=https://www.kdocs.cn/l/你的多维表分享链接ID
EXCEL_URL=https://www.kdocs.cn/l/你的Excel或智能表格分享链接ID
```

- `TOKEN`：金山文档 Skill Token。可在[金山文档首页](https://www.kdocs.cn/latest)登录个人账号后，通过个人头像旁主菜单的「金山文档 Skill」入口获取，具体以官方界面为准。
- `DB_URL`、`EXCEL_URL`：完整文档分享链接。
- `.env` 只保存在本地，已通过 `.gitignore` 排除。不要把真实 Token 写进公开代码或提交记录。

两个 `example.py` 都会按文件位置加载项目根目录的 `.env`，从其他目录运行也能找到配置；已经存在的系统环境变量优先于 `.env`。仅复制主代码文件使用时，主代码只依赖 `requests`，不自动读取 `.env`。

## 多维表格

以下代码放在 `wps-cli-dbsheet` 目录下运行，或将 `wps_dbsheet_client.py` 放到自己的 Python 模块搜索路径中。

```python
import os
from pathlib import Path

from dotenv import load_dotenv
from wps_dbsheet_client import WPSDBSheetClient


if __name__ == "__main__":
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", encoding="utf-8-sig")

    with WPSDBSheetClient(url=os.environ["DB_URL"], token=os.environ["TOKEN"]) as client:
        result = client.query_records(
            sheet_name="客户表",
            filters={
                "mode": "AND",
                "criteria": [
                    {"field": "姓名", "op": "Equals", "values": ["张三"]},
                ],
            },
        )
        print("查询结果：", result)
```

增删改示例，替换为真实表名、字段名和记录 ID 后按需执行：

```python
# 增：直接传字段字典，无需包装 fields。
result = client.add_records(
    sheet_name="客户表",
    records=[{"姓名": "张三", "年龄": 25}, {"姓名": "李四", "年龄": 30}],
)

# 改：每条记录可以修改不同字段，未提供的字段保留原值。
result = client.update_records(
    sheet_name="客户表",
    records=[
        {"id": "记录ID一", "fields": {"年龄": 26}},
        {"id": "记录ID二", "fields": {"姓名": "李小四"}},
    ],
)

# 删：按记录 ID 删除多条记录。
result = client.delete_records(
    sheet_name="客户表",
    records=[{"id": "记录ID一"}, {"id": "记录ID二"}],
    mode="include",
)

# 同一个客户端可以操作同一文档中的另一张数据表。
result = client.query_records(sheet_name="订单表")
```

上面的增删改片段需要放在客户端仍然打开的作用域内，例如前一个示例的 `with` 语句中。`sheet_name` 是数据表名称，不是视图名称，也不是整个文档标题。

多维表格查询使用 `mode / criteria / op` 格式。`offset` 是服务端返回的游标字符串，不能自行累加为行号；`limit` 表示查询页大小。客户端不会自动遍历所有页面。

## Excel／智能表格

以下代码放在 `wps-cli-spreadsheet` 目录下运行，或将 `wps_sheet_client.py` 放到自己的 Python 模块搜索路径中。

```python
import os
from pathlib import Path

from dotenv import load_dotenv
from wps_sheet_client import WPSSheetClient


if __name__ == "__main__":
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", encoding="utf-8-sig")

    with WPSSheetClient(url=os.environ["EXCEL_URL"], token=os.environ["TOKEN"]) as client:
        result = client.get_range_data(sheet_name="工作表1", range="A1:C10")
        print("读取结果：", result)

        # 条件查询：col=0 表示查询区域的第一列。
        result = client.query_records(
            sheet_name="工作表1",
            range="A1:C100",
            filters={"search": [{"col": 0, "value": ["张三"]}]},
            page=1,
            limit=100,
        )
        print("筛选结果：", result)
```

增删改示例，同样放在客户端打开的作用域内按需执行：

```python
# 增：在已使用区域末尾追加多行。
result = client.add_rows(sheet_name="工作表1", values=[["张三", 25], ["李四", 30]])

# 改：从 A2 开始写入二维数据，覆盖相应位置。
result = client.write_data(sheet_name="工作表1", start_cell="A2", values=[["张三", 26]])

# 删：删除第 2 行开始的两个整行，下方内容上移。
result = client.delete_rows(sheet_name="工作表1", start_row=2, count=2)

# 切换同一文件中的其他工作表。
result = client.get_range_data(sheet_name="工作表2", range="A1:B5")
```

`sheet_name` 是文件底部的工作表标签名称。A1 区域和便捷方法中的行号从 1 开始；原生坐标对象使用从 0 开始的坐标。`write_data` 中以 `=` 开头的字符串按公式写入，`None` 写为空字符串。

Excel／智能表格的筛选协议与多维表格不同，不能直接混用。这里的 `page` 为从 1 开始的页码，`limit` 为每页条数。

## 运行项目示例

配置 `.env`，并检查 `example.py` 中当前启用的操作、表名和字段后，在根目录执行：

```powershell
python ".\wps-cli-dbsheet\example.py"
python ".\wps-cli-spreadsheet\example.py"
```

新增、修改和删除会实际操作在线文档。初次使用可以先调用 `get_schema()` 或 `get_sheets_info()` 确认表名称，再执行读取和写入。

## 返回结果与错误处理

普通接口保留完整网关响应，不统一截取 `data`。`add_rows()` 为逐行追加的组合方法，返回 `success`、`count` 和每行的 `results`。

客户端支持普通 JSON 和 SSE 事件流响应，默认不继承系统代理，也不自动重试写请求。请求头中的客户端标识由内部生成。

```python
from wps_dbsheet_client import WPSDBSheetError

try:
    result = client.query_records(sheet_name="客户表")
except WPSDBSheetError as error:
    print("调用失败：", str(error))
    print("HTTP 状态：", error.status_code, "；业务码：", error.code)
```

智能表格版本使用对应的 `WPSSheetError`。表名不存在或重复时会报错，不会自动回退到其他表。按名称操作时会先查询结构定位 ID，因此一次业务调用可能包含额外的只读请求。

多行追加不是跨行事务；中途失败时，异常附加信息中的 `completed_rows` 表示已确认完成的行数。网络超时后应先查询确认状态，再决定是否重试，以免重复新增。

## 实现与验证范围

- 基于 `kdocs-cli / dbsheet-cli 2.7.3` 的命令参数及实际 HTTP 请求实现。网关协议以后可能变化。
- 已完成本地参数映射、不同表名切换、JSON／SSE 解析和批量处理相关验证，并做过真实文档的只读联调。
- 未在真实文档上逐项验证全部写接口；具体权限、字段约束、配额和文件类型支持以服务端及官方文档为准。
- 本项目为第三方 Python 封装。使用前请阅读[官方文档](https://www.kdocs.cn/l/cam5nixIMarV)，并使用自己有权限访问的文档和凭据。

## 许可证

本项目采用 [MIT License](LICENSE)。允许使用、修改、商用及再分发，需保留版权声明和许可证文本。
