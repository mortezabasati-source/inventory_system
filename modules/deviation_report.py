import pandas as pd


def deviation_report(checks, items):
    """Keep one row per check, including repeated checks on the same day."""
    rows = checks.copy()
    rows['SI_Code'] = rows['SI_Code'].astype(str)
    columns = ['Sl', 'Pris (Kr)', 'Vikt/Pcs']
    prices = items.reindex(columns=columns).copy()
    prices['Sl'] = prices['Sl'].astype(str)
    prices = prices.drop_duplicates('Sl').set_index('Sl')
    price = pd.to_numeric(prices['Pris (Kr)'], errors='coerce')
    weight = pd.to_numeric(prices['Vikt/Pcs'], errors='coerce')
    unit_price = price / weight.where(weight > 0, 1)
    amounts = rows['Deviation'] * rows['SI_Code'].map(unit_price).fillna(0.0)
    # Sum whole öre so the metrics agree with the displayed line amounts.
    ore = (amounts * 100).round().astype('int64')
    rows['Financial_Deviation'] = ore / 100
    return rows, ore[ore < 0].sum() / 100, ore[ore > 0].sum() / 100
