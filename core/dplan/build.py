"""把證據鏈組成 D-Plan：sources→observations→market_view/inferences→decisions/no_trade→orders

ID 規則：大寫前綴+數字，從 1 連續遞增、不跳號、不補零，每日重新起算
"""

def build_dplan(date, context):
    raise NotImplementedError

