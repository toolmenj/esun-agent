"""官方委託公式（不可手調）：
  target_shares = floor(target_weight * prev_nav / prev_close / 1000) * 1000
  order_shares  = target_shares - current_shares
並產生 derivation_detail 說明字串
"""

def build_orders(targets, holdings, prev_nav, prev_close):
    raise NotImplementedError

def derivation_detail(*args, **kwargs):
    raise NotImplementedError

