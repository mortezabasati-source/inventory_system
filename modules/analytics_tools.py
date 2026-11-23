"""Closed set of deterministic analysis operations over an immutable snapshot."""
import json
import math
from collections import deque
from datetime import date

import pandas as pd

from modules.inventory_engine import calculate_current_stock
from modules.product_cost import calculate_product_cost_and_margin


class AnalysisError(ValueError):
    pass


SPECS = {
    "materials": ("Sök insatsvaror/artiklar efter item_id (artikelnummer/Sl), name (del av namn) eller supplier. Visar registrerat inköpspris i SEK, prisenhet, förpackningsmängd och beräknat pris per basenhet. Använd för frågor om vad en råvara kostar, även utan lagersaldo eller BOM.", {"item_id", "name", "supplier", "limit"}, ()),
    "current_stock": ("Aktuellt lagersaldo, inte historiskt saldo", {"item_id", "supplier", "limit"}, ()),
    "inbound": ("Inleveranser i basenheter", {"item_id", "supplier", "start_date", "end_date", "group_by", "limit"}, ("item", "supplier", "day", "total")),
    "production": ("Producerade antal, inte försäljning", {"product_id", "start_date", "end_date", "group_by", "limit"}, ("product", "day", "total")),
    "consumption": ("Materialförbrukning enligt nuvarande BOM och produktionslogg", {"item_id", "product_id", "start_date", "end_date", "group_by", "limit"}, ("item", "product", "day", "total")),
    "deviations": ("Stickprovsavvikelser i basenheter", {"item_id", "start_date", "end_date", "group_by", "limit"}, ("item", "day", "total")),
    "margins": ("Nuvarande kalkylerad produktkostnad och marginal, inte faktisk försäljningsvinst", {"product_id", "limit"}, ()),
    "products": ("Sök färdiga produkter efter product_id eller name (del av namn). Visar produktnamn och registrerat utpris i SEK utan krav på BOM eller kostnadsunderlag.", {"product_id", "name", "limit"}, ()),
    "recipe": ("Nuvarande direkta recept/BOM-rader per produkt, även utan produktion eller priser. quantity skalar receptet till önskat antal produkter (standard 1). Underprodukter visas som egna komponenter; fråga om deras recept vid behov.", {"product_id", "product_name", "item_id", "quantity", "limit"}, ()),
    "inventory_value": ("Aktuellt lagervärde per råvara i SEK: saldo i basenheter gånger nuvarande inköpspris per basenhet. Använd summary=sum för totalt lagervärde; saknade priser redovisas som okända.", {"item_id", "item_name", "supplier", "limit"}, ()),
}

# Only these numeric fields may be sorted/aggregated. No model-supplied code.
METRICS = {
    "materials": ("Pris (Kr)", "Cost_Per_Base_Unit_SEK"),
    "products": ("Utpris",),
    "recipe": ("Förbrukning", "Required_Qty"),
    "current_stock": ("Current_Stock", "Initial_Base_Stock", "Total_Inbound", "Total_Consumed", "Total_Deviation"),
    "inventory_value": ("Stock_Value_SEK",),
    "inbound": ("Total_Base_Qty",),
    "production": ("Quantity_Produced",),
    "consumption": ("Consumed_Qty",),
    "deviations": ("Deviation",),
    "margins": ("Kostpris", "Utpris", "Vinstmarginal (%)"),
}
for _name, (_description, _fields, _groups) in list(SPECS.items()):
    _fields = _fields | {"offset", "sort_by", "sort_order", "summary", "metric"}
    if _name in ("current_stock", "inbound", "consumption", "deviations"):
        _fields.add("item_name")
    if _name in ("production", "consumption", "margins"):
        _fields.add("product_name")
    SPECS[_name] = (_description + " Stöder offset för nästa sida, sort_by/sort_order för rangordning och summary/metric för beräkning över ALLA matchande rader före sidindelning.", _fields, _groups)


def declarations():
    functions = []
    for name, (description, fields, groups) in SPECS.items():
        properties = {}
        for field in sorted(fields):
            spec = {"type": "integer" if field in ("limit", "offset") else "number" if field == "quantity" else "string"}
            if field in ("start_date", "end_date"):
                spec["description"] = "Inclusive date YYYY-MM-DD"
            if field == "group_by":
                spec["enum"] = list(groups)
            if field == "limit":
                spec["description"] = "Maximum returned rows, 1 to 100; default 100"
            if field in ("name", "item_name", "product_name"):
                spec["description"] = "Case-insensitive literal name substring; may match multiple records"
            if field == "offset":
                spec["description"] = "Zero-based row offset; default 0. Use next_offset for next page."
            if field in ("sort_by", "metric"):
                spec["enum"] = list(METRICS[name])
            if field == "sort_order":
                spec["enum"] = ["asc", "desc"]
            if field == "summary":
                spec["enum"] = ["count", "sum", "average", "min", "max"]
                spec["description"] = "Aggregate complete filtered result, not just the returned page. metric required except for count."
            properties[field] = spec
        functions.append({"name": name, "description": description,
                          "parameters": {"type": "object", "properties": properties}})
    return functions


def validate(name, args):
    if name not in SPECS or not isinstance(args, dict):
        raise AnalysisError("Okänt analysverktyg.")
    if set(args) - SPECS[name][1]:
        raise AnalysisError("Otillåtna parametrar.")
    for key, value in args.items():
        if key == "limit":
            if type(value) is not int or not 1 <= value <= 100:
                raise AnalysisError("limit måste vara ett heltal mellan 1 och 100.")
        elif key == "offset":
            if type(value) is not int or not 0 <= value <= 1_000_000:
                raise AnalysisError("offset måste vara ett heltal mellan 0 och 1000000.")
        elif key == "quantity":
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 1_000_000:
                raise AnalysisError("quantity måste vara ett positivt ändligt tal, högst 1000000.")
        elif not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise AnalysisError("Ogiltigt parametervärde.")
        if key in ("start_date", "end_date"):
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError()
            except ValueError:
                raise AnalysisError("Datum måste anges som YYYY-MM-DD.") from None
    if args.get("start_date", "") > args.get("end_date", "9999-12-31"):
        raise AnalysisError("Startdatum ligger efter slutdatum.")
    if "group_by" in args and args["group_by"] not in SPECS[name][2]:
        raise AnalysisError("Ogiltig gruppering.")
    for field in ("sort_by", "metric"):
        if field in args and args[field] not in METRICS[name]:
            raise AnalysisError("Ogiltigt numeriskt fält.")
    if args.get("sort_order", "asc") not in ("asc", "desc"):
        raise AnalysisError("Ogiltig sorteringsordning.")
    if "summary" in args:
        if args["summary"] not in ("count", "sum", "average", "min", "max"):
            raise AnalysisError("Ogiltig sammanställning.")
        if args["summary"] != "count" and "metric" not in args:
            raise AnalysisError("metric krävs för numerisk sammanställning.")
        if args["summary"] == "sum" and args.get("metric") == "Vinstmarginal (%)":
            raise AnalysisError("Procentmarginaler kan inte summeras; använd average.")
    if name == "recipe" and not ({"product_id", "product_name"} & set(args)):
        raise AnalysisError("Ange product_id eller product_name för receptet.")


def require(frame, columns, source):
    if not frame.empty and not set(columns).issubset(frame.columns):
        raise AnalysisError(f"Obligatoriska kolumner saknas i {source}.")
    if frame.empty:
        return frame.reindex(columns=list(dict.fromkeys([*frame.columns, *columns])))
    return frame


def numeric(frame, columns, source):
    for column in columns:
        values = pd.to_numeric(frame[column], errors="coerce")
        if values.isna().any() or not values.map(lambda x: math.isfinite(float(x))).all():
            raise AnalysisError(f"Ogiltiga tal i {source}: {column}.")
        frame[column] = values


def apply_blank_default(frame, column, default):
    """Use an established app default only for empty cells, never invalid text."""
    values = frame[column]
    blank = values.isna() | values.astype(str).str.strip().eq("")
    count = int(blank.sum())
    if count:
        frame[column] = values.astype(object).mask(blank, default)
    return count


def check_bom_cycles(frame):
    """Topological check also protects stock/consumption tools without recursion."""
    nodes = set(frame["Produkt_id"].astype(str))
    graph = {node: set() for node in nodes}
    for parent, child in zip(frame["Produkt_id"].astype(str), frame["SI"].astype(str)):
        if child in nodes:
            graph[parent].add(child)
    incoming = dict.fromkeys(nodes, 0)
    for children in graph.values():
        for child in children:
            incoming[child] += 1
    ready = deque(node for node, count in incoming.items() if count == 0)
    visited = 0
    while ready:
        node = ready.popleft()
        visited += 1
        for child in graph[node]:
            incoming[child] -= 1
            if incoming[child] == 0:
                ready.append(child)
    if visited != len(nodes):
        raise AnalysisError("Cykel i BOM.")


def filtered(frame, args, id_column=None):
    for key, column in (("item_id", id_column or "SI_Code"), ("product_id", "Product_ID"), ("supplier", "Leverantör")):
        if key in args:
            if column not in frame:
                raise AnalysisError(f"Kolumn saknas för filter: {key}.")
            frame = frame[frame[column].astype(str).str.strip() == args[key].strip()]
    if "Datum" in frame:
        dates = pd.to_datetime(frame["Datum"], errors="coerce")
        if dates.isna().any():
            raise AnalysisError("Ogiltiga datum i loggen.")
        frame = frame.copy()
        frame["Datum"] = dates.dt.strftime("%Y-%m-%d")
        for key, operator in (("start_date", "ge"), ("end_date", "le")):
            if key in args:
                frame = frame[getattr(frame["Datum"], operator)(args[key])]
    return frame


def name_filter(frame, column, value):
    return frame[frame[column].astype(str).str.casefold().str.contains(value.strip().casefold(), regex=False)]


def unique_ids(frame, column, source):
    if frame[column].duplicated().any():
        raise AnalysisError(f"Dubbla ID i {source}: {column}.")


def scope_frames(frames, name, args):
    """Select dependency rows before validating values; never change the snapshot."""
    id_columns = {"Insatsvara": ("Sl",), "Products": ("Produkt_id",),
                  "BOM": ("Produkt_id", "SI"), "Production_Log": ("Product_ID",),
                  "Inbound_Log": ("SI_Code",), "Stickprov_Log": ("SI_Code",)}
    for source, columns in id_columns.items():
        for column in columns:
            if source in frames and column in frames[source]:
                frames[source][column] = frames[source][column].astype(str).str.strip()

    def select(source, column, ids):
        if source in frames and column in frames[source]:
            frames[source] = frames[source][frames[source][column].isin(ids)].copy()

    material_ids = None
    material_name = args.get("item_name", args.get("name") if name == "materials" else None)
    if "item_id" in args:
        material_ids = {args["item_id"].strip()}
    if material_name is not None or ("supplier" in args and name in ("materials", "current_stock", "inventory_value")):
        frame = require(frames.get("Insatsvara", pd.DataFrame()), ["Sl", "Insatsvara"], "Insatsvara")
        if material_name is not None:
            frame = name_filter(frame, "Insatsvara", material_name)
        if "supplier" in args and name in ("materials", "current_stock", "inventory_value"):
            frame = filtered(frame, {"supplier": args["supplier"]})
        ids = set(frame["Sl"])
        material_ids = ids if material_ids is None else material_ids & ids

    product_ids = None
    if "product_id" in args:
        product_ids = {args["product_id"].strip()}
    product_name = args.get("product_name", args.get("name") if name == "products" else None)
    if product_name is not None:
        frame = require(frames.get("Products", pd.DataFrame()), ["Produkt_id", "Produkt_namn"], "Products")
        ids = set(name_filter(frame, "Produkt_namn", product_name)["Produkt_id"])
        product_ids = ids if product_ids is None else product_ids & ids
    if product_ids is not None:
        if name != "recipe":
            select("Products", "Produkt_id", product_ids)
        select("Production_Log", "Product_ID", product_ids)
    if name == "consumption" and "Production_Log" in frames:
        log = require(frames["Production_Log"], ["Datum", "Product_ID", "Quantity_Produced"], "Production_Log")
        frames["Production_Log"] = filtered(log, {key: args[key] for key in ("start_date", "end_date") if key in args})
        select("BOM", "Produkt_id", set(frames["Production_Log"]["Product_ID"]))

    if name == "margins":
        # Follow nested recipe dependencies, excluding unrelated products/BOM.
        products = require(frames.get("Products", pd.DataFrame()), ["Produkt_id"], "Products")
        bom = require(frames.get("BOM", pd.DataFrame()), ["Produkt_id", "SI", "Förbrukning"], "BOM")
        needed = set(products["Produkt_id"])
        pending = set(needed)
        while pending:
            rows = bom[bom["Produkt_id"].isin(pending)]
            qty = pd.to_numeric(rows["Förbrukning"], errors="coerce")
            children = set(rows.loc[qty.ne(0) & rows["Förbrukning"].astype(str).str.strip().ne(""), "SI"])
            pending = children - needed
            needed.update(children)
        select("BOM", "Produkt_id", needed)
        select("Insatsvara", "Sl", needed)
    elif name in ("current_stock", "inventory_value") and material_ids is not None:
        select("Insatsvara", "Sl", material_ids)
        select("Inbound_Log", "SI_Code", material_ids)
        select("Stickprov_Log", "SI_Code", material_ids)
        select("BOM", "SI", material_ids)
        if "BOM" in frames and "Produkt_id" in frames["BOM"]:
            select("Production_Log", "Product_ID", set(frames["BOM"]["Produkt_id"]))
    elif name in ("materials", "inbound", "deviations", "consumption", "recipe"):
        if name in ("consumption", "recipe"):
            if product_ids is not None:
                select("BOM", "Produkt_id", product_ids)
            if material_ids is not None:
                select("BOM", "SI", material_ids)
                if name == "consumption" and "BOM" in frames and "Produkt_id" in frames["BOM"]:
                    select("Production_Log", "Product_ID", set(frames["BOM"]["Produkt_id"]))
            if name == "recipe" and "BOM" in frames and "SI" in frames["BOM"]:
                components = set(frames["BOM"]["SI"])
                select("Insatsvara", "Sl", components)
                select("Products", "Produkt_id", components | set(frames["BOM"]["Produkt_id"]))
        if material_ids is not None:
            select("Insatsvara", "Sl", material_ids)
            select("Inbound_Log", "SI_Code", material_ids)
            select("Stickprov_Log", "SI_Code", material_ids)


def price_materials(frame, warnings):
    """Return price metadata, retaining unknown values instead of defaulting to zero."""
    result = frame.reindex(columns=["Sl", "Insatsvara", "Typ", "Leverantör", "Vikt/Pcs", "Pris (Kr)", "Pris_Enhet"]).copy()
    if "Pris_Enhet" not in frame:
        result["Pris_Enhet"] = "pkg"
        warnings.append("Pris_Enhet saknas; pkg (SEK per förpackning) används enligt appens befintliga prisberäkning.")
    for column in ("Vikt/Pcs", "Pris (Kr)"):
        values = pd.to_numeric(result[column], errors="coerce")
        valid = values.notna() & values.map(lambda value: math.isfinite(float(value))) & values.ge(0)
        if (~valid).any():
            warnings.append(f"{int((~valid).sum())} saknade eller ogiltiga {column}-värden; visas som okända, inte noll.")
        result[column] = values.where(valid)
    costs = []
    for _, row in result.iterrows():
        price, size = row["Pris (Kr)"], row["Vikt/Pcs"]
        unit = str(row["Pris_Enhet"]).strip().lower()
        cost = None
        if pd.notna(price):
            if str(row["Typ"]).strip().lower() == "g" and unit in ("g", "kg"):
                cost = price / (1000 if unit == "kg" else 1)
            elif unit == "pkg" and pd.notna(size) and size > 0:
                cost = price / size
        costs.append(cost if cost is not None and math.isfinite(cost) else None)
    result["Cost_Per_Base_Unit_SEK"] = pd.Series(costs, index=result.index, dtype=float)
    result["Currency"] = "SEK"
    if result["Cost_Per_Base_Unit_SEK"].isna().any():
        warnings.append("Pris per basenhet kan inte beräknas för vissa artiklar: kontrollera prisenhet och positiv Vikt/Pcs. Registrerat pris visas när det finns.")
    warnings.append("Pris (Kr) är registrerat nuvarande inköpspris per Pris_Enhet (pkg = förpackning). Vikt/Pcs anger antal basenheter (Typ) per förpackning. Cost_Per_Base_Unit_SEK är SEK per Typ; det är inte automatiskt pris per fysisk grönsak. Historiska inköpspriser stöds inte.")
    return result


def summarize(result, name, args):
    operation = args["summary"]
    if operation == "count":
        return pd.DataFrame([{"Row_Count": len(result)}])
    metric = args["metric"]
    if name == "materials":
        units = ["Typ", "Pris_Enhet"] if metric == "Pris (Kr)" else ["Typ"]
    elif name in ("current_stock", "recipe"):
        units = ["Typ"] if name == "current_stock" else ["Unit"]
    elif name in ("inbound", "production", "consumption", "deviations"):
        units = ["Unit"]
    else:
        units = []  # Product prices and inventory values are all SEK.
    if units and result[units].isna().any().any():
        raise AnalysisError("Enhet saknas; numerisk sammanställning kan inte göras säkert.")
    groups = result.groupby(units, dropna=False, sort=True) if units else [((), result)]
    rows = []
    for key, frame in groups:
        key = key if isinstance(key, tuple) else (key,)
        values = pd.to_numeric(frame[metric], errors="coerce")
        valid = values.notna() & values.map(lambda value: math.isfinite(float(value)))
        # An incomplete aggregate is unknown. Never present a partial value as total.
        value = None
        if valid.all() and len(values):
            value = getattr(values, {"average": "mean"}.get(operation, operation))()
        rows.append({**dict(zip(units, key)), "Metric": metric, "Operation": operation,
                     "Value": value, "Row_Count": len(frame), "Unknown_Count": int((~valid).sum())})
    return pd.DataFrame(rows, columns=[*units, "Metric", "Operation", "Value", "Row_Count", "Unknown_Count"])


class AnalysisTools:
    def __init__(self, snapshot):
        self.frames = {name: frame.copy(deep=True) for name, frame in snapshot["frames"].items()}
        self.fetched_at = snapshot["fetched_at"]

    def execute(self, name, args):
        validate(name, args)
        f = {key: value.copy(deep=True) for key, value in self.frames.items()}
        scope_frames(f, name, args)
        sources = []
        warnings = []

        def table(source, columns, numbers=()):
            if source not in f:
                raise AnalysisError(f"Datakälla saknas: {source}.")
            result = require(f[source], columns, source)
            if source == "Inbound_Log" and "supplier" in args:
                result = filtered(result, {"supplier": args["supplier"]})
            if source.endswith("_Log") and ("start_date" in args or "end_date" in args):
                result = filtered(result, {key: args[key] for key in ("start_date", "end_date") if key in args})
            if source == "BOM" and "Förbrukning" in numbers:
                count = apply_blank_default(result, "Förbrukning", 0)
                if count:
                    warnings.append(f"{count} tomma Förbrukning-värden i BOM tolkas som 0 förbrukning, enligt appens befintliga beräkning. Dessa receptdelar saknar angiven mängd; kontrollera receptet vid behov. Källdata ändras inte.")
            numeric(result, numbers, source)
            if source == "BOM":
                result["Produkt_id"] = result["Produkt_id"].astype(str).str.strip()
                result["SI"] = result["SI"].astype(str).str.strip()
                check_bom_cycles(result)
            sources.append(source)
            return result

        def materials(*, stock=False, cost=False):
            columns = ["Sl", "Insatsvara", "Typ"]
            numbers = []
            if stock:
                columns.extend(["Vikt/Pcs", "Antal", "Leverantör"])
                numbers.extend(["Vikt/Pcs", "Antal"])
            if cost:
                columns.extend(["Vikt/Pcs", "Pris (Kr)"])
                numbers.extend(["Vikt/Pcs", "Pris (Kr)"])
            frame = table("Insatsvara", columns)
            if stock:
                count = apply_blank_default(frame, "Antal", 0)
                if count:
                    # Match the existing stock engine's opening-balance default
                    # on this snapshot only. Nonempty invalid values still fail.
                    warnings.append(f"{count} tomma Antal-värden i Insatsvara tolkas som 0 i ingående saldo, enligt appens befintliga beräkning. Källdata ändras inte.")
            numeric(frame, numbers, "Insatsvara")
            frame["Sl"] = frame["Sl"].astype(str).str.strip()
            unique_ids(frame, "Sl", "Insatsvara")
            return frame

        def attach_units(frame, insats):
            # BOM/log sheets may already contain Insatsvara or Typ. Always use
            # authoritative material metadata, avoiding pandas' _x/_y suffixes.
            frame = frame.drop(columns=["Sl", "Insatsvara", "Typ", "Unit"], errors="ignore").copy()
            frame["SI_Code"] = frame["SI_Code"].astype(str).str.strip()
            result = frame.merge(insats[["Sl", "Insatsvara", "Typ"]], left_on="SI_Code", right_on="Sl", how="left", validate="many_to_one")
            if (result["Typ"].isna() | result["Typ"].astype(str).str.strip().eq("")).any():
                raise AnalysisError("Artikel saknas i Insatsvara; enhet kan inte fastställas.")
            return result.rename(columns={"Typ": "Unit"})

        if name == "materials":
            result = price_materials(materials(), warnings)
            result = result.sort_values("Sl", kind="stable")
        elif name == "products":
            result = table("Products", ["Produkt_id", "Produkt_namn"]).copy()
            unique_ids(result, "Produkt_id", "Products")
            result = result.reindex(columns=["Produkt_id", "Produkt_namn", "Utpris"])
            prices = pd.to_numeric(result["Utpris"], errors="coerce")
            valid = prices.notna() & prices.map(lambda value: math.isfinite(float(value))) & prices.ge(0)
            result["Utpris"] = prices.where(valid)
            if (~valid).any():
                warnings.append("Saknade eller ogiltiga utpriser visas som okända, inte noll.")
            result = result.rename(columns={"Produkt_id": "Product_ID"}).sort_values("Product_ID", kind="stable")
            result["Currency"] = "SEK"
        elif name == "recipe":
            result = table("BOM", ["Produkt_id", "SI", "Förbrukning"], ["Förbrukning"]).copy()
            insats = materials()
            products = table("Products", ["Produkt_id", "Produkt_namn"])
            unique_ids(products, "Produkt_id", "Products")
            # Recipe lookup needs metadata, not prices or production logs.
            material_names = insats.set_index("Sl")["Insatsvara"]
            material_units = insats.set_index("Sl")["Typ"]
            product_names = products.set_index("Produkt_id")["Produkt_namn"]
            result["Component_Name"] = result["SI"].map(material_names).fillna(result["SI"].map(product_names)).fillna(result["SI"])
            units = result.get("Enhet", pd.Series(index=result.index, dtype=object))
            result["Unit"] = result["SI"].map(material_units).fillna(units)
            result["Unit"] = result["Unit"].mask(result["Unit"].astype(str).str.strip().eq(""))
            if result["Unit"].isna().any():
                warnings.append("Enhet saknas för vissa receptdelar; blanda inte deras mängder.")
            result["Required_Qty"] = result["Förbrukning"] * args.get("quantity", 1)
            result = result.reindex(columns=["Produkt_id", "SI", "Component_Name", "Unit", "Förbrukning", "Required_Qty"])
            result = result.sort_values(["Produkt_id", "SI"], kind="stable")
            warnings.append("Direkta receptdelar enligt nuvarande BOM; underprodukter expanderas inte. Förbrukning avser en produkt; Required_Qty avser quantity.")
        elif name in ("current_stock", "inventory_value"):
            insats = materials(stock=True)
            bom = table("BOM", ["Produkt_id", "SI", "Förbrukning"], ["Förbrukning"])
            inbound = table("Inbound_Log", ["SI_Code", "Total_Base_Qty"], ["Total_Base_Qty"])
            production = table("Production_Log", ["Product_ID", "Quantity_Produced"], ["Quantity_Produced"])
            deviations = table("Stickprov_Log", ["SI_Code", "Deviation"], ["Deviation"])
            result = calculate_current_stock(insats, bom, inbound, production, deviations)
            result = filtered(result, args, "Sl")
            if "Total_Deviation" not in result:
                result["Total_Deviation"] = 0.0
            result = result.reindex(columns=["Sl", "Insatsvara", "Typ", "Leverantör", "Initial_Base_Stock", "Total_Inbound", "Total_Consumed", "Total_Deviation", "Current_Stock"])
            result = result.sort_values("Current_Stock", kind="stable")
            warnings.append("Aktuellt saldo använder appens befintliga beräkning och nuvarande BOM; historiskt saldo stöds inte.")
            warnings.append("Raderna är sorterade efter aktuellt saldo, stigande.")
            if name == "inventory_value":
                prices = price_materials(insats, warnings)[["Sl", "Cost_Per_Base_Unit_SEK"]]
                result = result.merge(prices, on="Sl", how="left", validate="one_to_one")
                result["Stock_Value_SEK"] = result["Current_Stock"] * result["Cost_Per_Base_Unit_SEK"]
                result["Currency"] = "SEK"
                warnings.append("Lagervärde i SEK med nuvarande inköpspriser, inklusive negativa saldon; inte historiskt bokfört värde.")
        elif name == "margins":
            insats = materials(cost=True)
            products = table("Products", ["Produkt_id", "Produkt_namn", "Utpris"], ["Utpris"])
            products["Produkt_id"] = products["Produkt_id"].astype(str).str.strip()
            bom = table("BOM", ["Produkt_id", "SI", "Förbrukning"], ["Förbrukning"])
            known_materials = self.frames["Insatsvara"].get("Sl", pd.Series(dtype=str))
            known = set(known_materials.astype(str).str.strip()) | set(bom["Produkt_id"])
            unknown = ~bom["SI"].isin(known)
            if (unknown & bom["Förbrukning"].ne(0)).any():
                raise AnalysisError("BOM refererar till okända artiklar med förbrukning som inte är noll; deras kostnad kan inte fastställas.")
            ignored = int((unknown & bom["Förbrukning"].eq(0)).sum())
            if ignored:
                warnings.append(f"{ignored} BOM-rader har tomt eller okänt artikel-ID och 0 förbrukning. De bidrar med 0 till kostnaden och hindrar inte marginalberäkningen. Källdata ändras inte.")
            if set(products["Produkt_id"].astype(str)) - known:
                raise AnalysisError("BOM eller kostnadsunderlag saknas för en produkt.")
            # Zero-quantity rows contribute no cost and need no price metadata.
            bom = bom[bom["Förbrukning"].ne(0)].copy()
            consumed_ids = set(bom["SI"])
            consumed_materials = insats[insats["Sl"].isin(consumed_ids)]
            if (consumed_materials["Vikt/Pcs"] <= 0).any():
                raise AnalysisError("Vikt/Pcs måste vara positiv för kostnadsberäkning.")
            try:
                result = calculate_product_cost_and_margin(products, bom, insats)
            except (ValueError, RecursionError):
                raise AnalysisError("Cykel eller ogiltig struktur i BOM.") from None
            result = filtered(result.rename(columns={"Produkt_id": "Product_ID"}), args)
            result = result.reindex(columns=["Product_ID", "Produkt_namn", "Utpris", "Kostpris", "Vinstmarginal (%)"])
            result = result.sort_values("Vinstmarginal (%)", kind="stable")
            warnings.append("Kalkylerad marginal i SEK med nuvarande priser och BOM; inte faktisk försäljningsvinst.")
            warnings.append("Raderna är sorterade efter kalkylerad marginal, stigande.")
        else:
            insats = materials() if name != "production" else None
            if name == "production":
                result = table("Production_Log", ["Datum", "Product_ID", "Quantity_Produced"], ["Quantity_Produced"])
                result = filtered(result, args)
                result["Unit"] = "st"
                quantity, default_group = "Quantity_Produced", "product"
            elif name == "consumption":
                production = table("Production_Log", ["Datum", "Product_ID", "Quantity_Produced"], ["Quantity_Produced"])
                # Only product and date filters apply before the BOM join.
                production = filtered(production, {k: v for k, v in args.items() if k != "item_id"})
                bom = table("BOM", ["Produkt_id", "SI", "Förbrukning"], ["Förbrukning"])
                production["Product_ID"] = production["Product_ID"].astype(str)
                bom["Produkt_id"] = bom["Produkt_id"].astype(str)
                if set(production["Product_ID"]) - set(bom["Produkt_id"]):
                    raise AnalysisError("BOM saknas för producerad produkt.")
                result = production.merge(bom, left_on="Product_ID", right_on="Produkt_id")
                result["Consumed_Qty"] = result["Quantity_Produced"] * result["Förbrukning"]
                result = result.rename(columns={"SI": "SI_Code"})
                quantity, default_group = "Consumed_Qty", "item"
                warnings.append("Förbrukning följer appens direkta BOM-rader och nuvarande recept; historiska recept finns inte.")
            elif name == "inbound":
                columns = ["Datum", "SI_Code", "Total_Base_Qty"]
                if "supplier" in args or args.get("group_by") == "supplier":
                    columns.append("Leverantör")
                result = table("Inbound_Log", columns, ["Total_Base_Qty"])
                quantity, default_group = "Total_Base_Qty", "item"
            else:
                result = table("Stickprov_Log", ["Datum", "SI_Code", "Deviation"], ["Deviation"])
                quantity, default_group = "Deviation", "item"
            if name != "production":
                result = attach_units(result, insats)
                result = filtered(result, args)
            group = args.get("group_by", default_group)
            column = {"item": "SI_Code", "product": "Product_ID", "supplier": "Leverantör", "day": "Datum", "total": "Unit"}[group]
            groups = ["Unit"] if group == "total" else [column, "Unit"]
            if group == "item":
                groups.insert(1, "Insatsvara")
            result = result.groupby(groups, dropna=False)[quantity].sum().reset_index()

        if "sort_by" in args:
            result = result.sort_values(args["sort_by"], ascending=args.get("sort_order", "asc") == "asc", kind="stable", na_position="last")
        totals = None
        if name == "production" and "summary" not in args:
            totals = summarize(result, name, {"summary": "sum", "metric": "Quantity_Produced"})
            if args.get("group_by", "product") == "product" and not result.empty:
                products = f.get("Products", pd.DataFrame())
                if {"Produkt_id", "Produkt_namn"}.issubset(products.columns):
                    labels = products.loc[products["Produkt_id"].isin(result["Product_ID"]), ["Produkt_id", "Produkt_namn"]].copy()
                    # Ambiguous labels must not invalidate valid production numbers.
                    duplicates = labels["Produkt_id"].duplicated(keep=False)
                    if duplicates.any():
                        warnings.append("Dubbla produkt-ID i Products; namn för dessa ID utelämnas, produktionsantal påverkas inte.")
                    labels = labels[~duplicates].rename(columns={"Produkt_id": "Product_ID"})
                    result = result.merge(labels, on="Product_ID", how="left", validate="many_to_one", sort=False)
                    sources.append("Products")
        if "summary" in args:
            result = summarize(result, name, args)
            warnings.append("Sammanställningen använder alla matchande rader före sidindelning. Okända värden ger okänt resultat, inte en ofullständig totalsumma.")
            if args.get("metric") == "Vinstmarginal (%)" and args["summary"] == "average":
                warnings.append("Medelmarginalen är ett oviktat aritmetiskt medelvärde, inte en sammanvägd försäljningsmarginal.")
        total_rows = len(result)
        limit = args.get("limit", 100)
        offset = args.get("offset", 0)
        result = result.iloc[offset:offset + limit]
        next_offset = offset + limit if offset + limit < total_rows else None
        truncated = offset > 0 or next_offset is not None
        if truncated:
            warnings.append(f"Visar {len(result)} av {total_rows} rader från offset {offset}; använd next_offset för nästa sida eller summary för hela urvalet.")
        if result.empty:
            warnings.append("Inga matchande data.")
        response = {"tool": name, "filters": args, "sources": list(dict.fromkeys(sources)),
                    "fetched_at": self.fetched_at, "total_rows": total_rows, "truncated": truncated,
                    "offset": offset, "next_offset": next_offset,
                    "warnings": warnings, "rows": json.loads(result.to_json(orient="records", date_format="iso"))}
        if totals is not None:
            response["totals"] = json.loads(totals.to_json(orient="records"))
        return response
