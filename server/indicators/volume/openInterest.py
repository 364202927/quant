from server.indicators.baseIndicators import *


class openInterest(baseIndicators):
    """持仓量指标 (OI): 单根变化、多空四象限(oi_state)、多尺度Delta_OI与级联骤降"""

    def init(self) -> None:
        self._steps = {'5m': 1, '1h': 12, '4h': 48}  # 基于5m基准K线的步长映射
        self._cascadeDrop = -0.015                    # 简版级联阈值: -1.5%

    def delimit(self, **kwargs) -> None:
        self._steps = kwargs.get('steps', self._steps)
        self._cascadeDrop = kwargs.get('cascadeDrop', self._cascadeDrop)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        self.apply(pf)
        return pdData(data=pf, style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return self.calculate(data)

    def apply(self, df: pd.DataFrame) -> None:
        """原地计算OI系列列(供独立调用与orderFlow复用)"""
        if 'oi' not in df.columns:
            raise KeyError("计算OI指标缺少必要列: oi")

        oi = df['oi'].ffill()
        df['oi_chg'] = df['oi'].diff()
        df['oi_pct'] = df['oi'].pct_change(fill_method=None) * 100.0
        for label, step in self._steps.items():
            df[f'delta_oi_{label}'] = oi.pct_change(periods=step)

        firstCol = f"delta_oi_{next(iter(self._steps))}"
        df['oi_cascade'] = df[firstCol] < self._cascadeDrop

        if 'close' not in df.columns:
            return
        priceChg = df['close'].diff()
        # 1: 多头建仓, -1: 空头建仓, 2: 空头回补, -2: 多头平仓/强平
        df['oi_state'] = np.select(
            [(priceChg > 0) & (df['oi_chg'] > 0),
             (priceChg < 0) & (df['oi_chg'] > 0),
             (priceChg > 0) & (df['oi_chg'] < 0),
             (priceChg < 0) & (df['oi_chg'] < 0)],
            [1, -1, 2, -2], default=0
        )