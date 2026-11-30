"""填写配置后运行；增删改按需取消注释，默认只查询。"""
import os
from pathlib import Path

from dotenv import load_dotenv
from wps_dbsheet_client import WPSDBSheetClient


if __name__ == "__main__":
    # 读取项目根目录的 .env，不受运行命令所在目录影响。
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", encoding="utf-8-sig")
    # 安装依赖：python -m pip install requests
    sheet_name = '数据表'  # 每次调用可指定不同表名。
    client = WPSDBSheetClient(
        token=os.environ.get("TOKEN"),
        url=os.environ.get("DB_URL"),  # 粘贴多维表的完整分享链接。
    )

    # 增：一次添加多条记录。
    result = client.add_records(sheet_name=sheet_name, records=[
        {"姓名": "张三", "年龄": 25},
        {"姓名": "李四", "年龄": 30},
    ])
    # print("新增结果：", result)

    # 改：记录 ID 从新增或查询结果获取。
    result = client.update_records(sheet_name=sheet_name, records=[
        {"id": "记录ID一", "fields": {"年龄": 26}},
        {"id": "记录ID二", "fields": {"年龄": 31}},
    ])
    # print("修改结果：", result)

    # 删：一次删除多条记录。
    # result = client.delete_records(sheet_name=sheet_name, 
    #     records=[{"id": "记录ID一"}, {"id": "记录ID二"}],
    #     mode="include",
    # )
    # print("删除结果：", result)

    # 查：字段名替换为实际列名；filters=None 表示查询全部记录的当前页。
    # result = client.query_records(sheet_name=sheet_name, filters={
    #     "mode": "AND",
    #     "criteria": [{"field": "姓名", "op": "Equals", "values": ["张三"]}],
    # })
    # print("查询结果：", result)
    client.close()
