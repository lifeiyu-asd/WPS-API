"""安装 requests 并填写 Skill Token；增删改按需取消注释，默认只读取数据。"""
import os
from pathlib import Path

from dotenv import load_dotenv
from wps_sheet_client import WPSSheetClient


if __name__ == "__main__":
    # 读取项目根目录的 .env，不受运行命令所在目录影响。
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", encoding="utf-8-sig")
    # 安装依赖：python -m pip install requests
    sheet_name = '工作表1'  # 每次调用可指定不同表名。
    client = WPSSheetClient(
        token=os.environ.get("TOKEN"),
        url=os.environ.get("EXCEL_URL"),
    )

    # 增：在已使用区域末尾追加多行，每行按列顺序填写。
    # result = client.add_rows(sheet_name=sheet_name, values=[
    #     ["张三", 25],
    #     ["李四", 30],
    # ])
    # print("新增结果：", result)

    # 改：从 A2 开始写入二维数据，覆盖对应单元格；以 = 开头的字符串为公式。
    # result = client.write_data(sheet_name=sheet_name, values=[
    #     ["张三", 26],
    #     ["李四", 31],
    # ], start_cell="A2")
    # print("修改结果：", result)

    # 删：从第 2 行开始删除 2 个整行，下方内容会上移；不是清空单元格。
    # result = client.delete_rows(sheet_name=sheet_name, start_row=2, count=2)
    # print("删除结果：", result)

    # 查：直接读取 A1:C10 区域，不需要知道工作表 ID。
    result = client.get_range_data(sheet_name=sheet_name, range="A1:C10")
    print("读取结果：", result)

    # 条件查：在 A1:C100 内搜索第一列的“张三”，col=0 表示查询区域的第一列。
    # result = client.query_records(sheet_name=sheet_name, range="A1:C100", filters={
    #     "search": [{"col": 0, "value": ["张三"]}],
    # }, page=1, limit=100)
    # print("筛选结果：", result)
    client.close()
