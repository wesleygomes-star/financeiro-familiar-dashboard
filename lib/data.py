"""Acesso aos dados do Google Sheets via Service Account."""
import json
from datetime import datetime
import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials

SHEET_ID = "1cl9heM5gZiMVbGlWa8j_BlYEa0MwBq40k_bK27H_qaA"
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]


@st.cache_resource
def _client():
    """Cria cliente gspread autenticado via Service Account.
    A key JSON vem dos secrets do Streamlit (em produção) ou de /tmp local.
    """
    if "gcp_service_account" in st.secrets:
        sa_info = dict(st.secrets["gcp_service_account"])
    else:
        # fallback dev local
        sa_info = json.load(open("/tmp/sa_key.json"))
    creds = Credentials.from_service_account_info(sa_info, scopes=SCOPES)
    return gspread.authorize(creds)


@st.cache_resource
def _spreadsheet():
    """Objeto Spreadsheet cacheado — `open_by_key` custa 1 leitura de metadados por chamada."""
    return _client().open_by_key(SHEET_ID)


@st.cache_resource
def _ws_map() -> dict:
    """Worksheets por nome (1 leitura de metadados por processo, não por acesso)."""
    return {w.title: w for w in _spreadsheet().worksheets()}


def _ws(name: str):
    m = _ws_map()
    if name not in m:  # aba nova criada depois do boot
        _ws_map.clear()
        m = _ws_map()
    return m[name]


def _com_retry(fn, tentativas: int = 4):
    """Cota do Sheets = 60 leituras/min por usuário (service account). Em 429, espera e
    tenta de novo em vez de estourar traceback na tela (21/09/2026)."""
    import time
    for i in range(tentativas):
        try:
            return fn()
        except gspread.exceptions.APIError as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code == 429 and i < tentativas - 1:
                time.sleep(4 * (2 ** i))
                continue
            raise


# Abas lidas numa ÚNICA chamada (values.batchGet). Antes: cada aba = 3 leituras (2 de metadados
# + 1 de valores) × 8 abas por rerun ≈ 27 leituras por clique de auditoria → cota estourava
# com 2 cliques/min (21/09/2026). Agora: 1 leitura por rerun, independente do nº de abas.
TABS_BATCH = [
    "Lançamentos", "Recorrentes", "Tetos", "Faturas", "Auditoria Fatura", "Auditoria Lançamento",
    "Bens", "AP Claudio Aportes", "Bens Snapshots", "Saldo Investido", "Metas", "Custos Ferramenta",
]


@st.cache_data(ttl=60, show_spinner="lendo a planilha…")
def _batch_values() -> dict:
    sh = _spreadsheet()
    ranges = [f"'{t}'" for t in TABS_BATCH]
    res = _com_retry(lambda: sh.values_batch_get(ranges, params={"valueRenderOption": "FORMATTED_VALUE"}))
    out = {}
    for t, vr in zip(TABS_BATCH, res.get("valueRanges", [])):
        out[t] = vr.get("values", [])
    return out


def _records_from_values(values: list) -> list:
    """Mesma saída do gspread get_all_records(numericise_ignore=['all']): lista de dicts com
    o header como chave, tudo string, linhas curtas completadas com ''. Colunas com header
    vazio são ignoradas (Lançamentos tem 14 colunas fantasma)."""
    if not values:
        return []
    header = [str(h).strip() for h in values[0]]
    keys = [(i, h) for i, h in enumerate(header) if h != ""]
    return [{h: (row[i] if i < len(row) else "") for i, h in keys} for row in values[1:]]


def _parse_data(s):
    """Converte string DD/MM/YYYY pra datetime, retorna NaT se inválido."""
    if isinstance(s, str) and "/" in s:
        try:
            return datetime.strptime(s, "%d/%m/%Y")
        except Exception:
            return pd.NaT
    return pd.NaT


# Canonicalização de categorias (fix encoding inconsistente acumulado)
CATEGORIAS_CANONICAS = {
    "vestuario": "Vestuário",
    "vestuário": "Vestuário",
    "saude": "Saúde",
    "saúde": "Saúde",
    "educacao": "Educação",
    "educação": "Educação",
    "financeiro & cartao": "Financeiro & Cartão",
    "financeiro & cartão": "Financeiro & Cartão",
    "alimentacao": "Alimentação",
    "alimentação": "Alimentação",
    "auxilio familiar": "Auxílio Familiar",
    "auxílio familiar": "Auxílio Familiar",
    "assinaturas & streaming": "Assinaturas & Streaming",
    "pro-labore": "Pró-labore",
    "pró-labore": "Pró-labore",
    "outros imoveis": "Outros Imóveis",
    "outros imóveis": "Outros Imóveis",
    "investimentos em imovel": "Investimentos em Imóvel",
    "investimentos em imóvel": "Investimentos em Imóvel",
}


def _normalizar_categoria(c):
    if not c or pd.isna(c):
        return ""
    return CATEGORIAS_CANONICAS.get(str(c).strip().lower(), str(c).strip())


def _parse_valor(v):
    """Aceita '1.234,56' (PT-BR) ou '1234.56' ou int. Retorna float."""
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("R$", "").replace(" ", "")
    if "," in s and "." in s:
        # PT-BR: ponto=milhar, vírgula=decimal
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except Exception:
        return 0.0


def _records_formatted(name: str):
    """Lê aba como records — FORMATTED_VALUE (default) + desliga numericise auto do gspread.
    Tudo vem como string formatada; meu parser converte com cuidado.
    """
    if name in TABS_BATCH:
        return _records_from_values(_batch_values().get(name, []))
    ws = _ws(name)
    return _com_retry(lambda: ws.get_all_records(numericise_ignore=["all"]))


@st.cache_data(ttl=60)
def load_lancamentos(incluir_cancelados: bool = False) -> pd.DataFrame:
    rows = _records_formatted("Lançamentos")
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # número da linha na planilha (header = linha 1) — usado pelos botões da auditoria (17/09/2026)
    df["row_number"] = df.index + 2
    df["Valor"] = df["Valor"].apply(_parse_valor)
    df["Data_dt"] = df["Data"].apply(_parse_data)
    df["Data Caixa_dt"] = df["Data Caixa"].apply(_parse_data)
    if "Categoria" in df.columns:
        df["Categoria"] = df["Categoria"].apply(_normalizar_categoria)
    # Coluna Mês Caixa (MM/YYYY) extraída de Data Caixa pra usar como pivot na visão Caixa
    df["Mês Caixa"] = df["Data Caixa_dt"].apply(
        lambda d: f"{d.month:02d}/{d.year}" if pd.notna(d) else ""
    )
    # Coluna Status (default Ativo se ausente ou vazio) — pra preservar histórico mas excluir
    # lançamentos cancelados dos totais. Toggle UI pode incluir cancelados na visão "TODOS".
    if "Status" not in df.columns:
        df["Status"] = "Ativo"
    else:
        # Case-insensitive: aceita "Ativo", "ativo", "ATIVO" etc; normaliza vazio → Ativo
        df["Status"] = df["Status"].astype(str).str.strip().replace("", "Ativo")
    if not incluir_cancelados:
        df = df[df["Status"].str.lower() != "cancelado"].copy()
    return df


@st.cache_data(ttl=60)
def load_recorrentes() -> pd.DataFrame:
    rows = _records_formatted("Recorrentes")
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["Valor"] = df["Valor"].apply(_parse_valor)
    df["Ativo_bool"] = df["Ativo"].astype(str).str.lower().isin(["sim", "yes", "true", "1"])
    return df


@st.cache_data(ttl=60)
def load_tetos() -> pd.DataFrame:
    rows = _records_formatted("Tetos")
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["Teto Mensal"] = df["Teto Mensal"].apply(_parse_valor)
    return df


def mes_anterior(competencia: str) -> str:
    """Recebe 'MM/YYYY' e retorna o mês anterior no mesmo formato.

    Ex: '05/2026' -> '04/2026'; '01/2026' -> '12/2025'.
    """
    try:
        m, y = competencia.split("/")
        m, y = int(m), int(y)
    except Exception:
        return ""
    m -= 1
    if m < 1:
        m = 12
        y -= 1
    return f"{m:02d}/{y}"


def progresso_mes(competencia: str) -> float:
    """Retorna a fração do mês já decorrida (0.0 a 1.0).

    Se o mês ainda não começou -> 0.0
    Se o mês já terminou -> 1.0
    Se é o mês atual -> dia_hoje / dias_no_mes
    """
    from calendar import monthrange
    try:
        m, y = competencia.split("/")
        m, y = int(m), int(y)
    except Exception:
        return 1.0
    hoje = datetime.now()
    if (y, m) < (hoje.year, hoje.month):
        return 1.0
    if (y, m) > (hoje.year, hoje.month):
        return 0.0
    dias_no_mes = monthrange(y, m)[1]
    return hoje.day / dias_no_mes


def meses_disponiveis(df: pd.DataFrame, modo: str = "Competência") -> list:
    """Lista de meses únicos no formato MM/YYYY.
    modo: 'Competência' usa coluna Competência, 'Caixa' usa Mês Caixa.
    """
    coluna = "Mês Caixa" if modo == "Caixa" else "Competência"
    if df.empty or coluna not in df.columns:
        return []
    valores = df[coluna].dropna()
    valores = valores[valores != ""]
    comps = valores.unique().tolist()
    def chave(c):
        try:
            m, y = c.split("/")
            return int(y) * 100 + int(m)
        except Exception:
            return 0
    return sorted(comps, key=chave, reverse=True)


def classificar_fixa_variavel(df_lancamentos: pd.DataFrame, df_recorrentes: pd.DataFrame) -> pd.DataFrame:
    """Adiciona coluna 'Tipo Despesa' = 'Fixa' ou 'Variável'.

    FIXA = o lançamento foi emparelhado com uma recorrente ATIVA pelo casamento robusto
    multi-sinal (valor ±20% + token de descrição ou categoria, melhor par global com consumo
    único — ver _emparelhar_recorrentes). Caso contrário, VARIÁVEL.

    Receitas mantêm 'Tipo Despesa' = '' (não se aplica).
    """
    out = df_lancamentos.copy()
    out["Tipo Despesa"] = ""

    if df_recorrentes.empty or "Ativo_bool" not in df_recorrentes.columns or _recorrentes_despesa(df_recorrentes).empty:
        out.loc[out["Tipo"] == "Despesa", "Tipo Despesa"] = "Variável"
        return out

    desp = out[out["Tipo"] == "Despesa"] if "Tipo" in out.columns else out
    casados = set(_emparelhar_recorrentes(desp, df_recorrentes).values())
    out.loc[out["Tipo"] == "Despesa", "Tipo Despesa"] = "Variável"
    for i in casados:
        out.at[i, "Tipo Despesa"] = "Fixa"
    return out


def filtrar(df: pd.DataFrame, competencia: str = None, pessoa: str = None, tipo: str = None, modo: str = "Competência") -> pd.DataFrame:
    """Filtra dataframe por mês (Competência ou Caixa, conforme modo), pessoa e/ou tipo."""
    out = df.copy()
    coluna_mes = "Mês Caixa" if modo == "Caixa" else "Competência"
    if competencia and coluna_mes in out.columns:
        out = out[out[coluna_mes] == competencia]
    if pessoa and "Pessoa" in out.columns:
        out = out[out["Pessoa"] == pessoa]
    if tipo and "Tipo" in out.columns:
        out = out[out["Tipo"] == tipo]
    return out


# ============================================================================
# Loaders adicionais (Faturas, Saldo Investido)
# ============================================================================

@st.cache_data(ttl=60)
def load_faturas() -> pd.DataFrame:
    rows = _records_formatted("Faturas")
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    if "Total" in df.columns:
        df["Total_num"] = df["Total"].apply(_parse_valor)
    if "Vencimento" in df.columns:
        df["Vencimento_dt"] = df["Vencimento"].apply(_parse_data)
    if "Fechamento" in df.columns:
        df["Fechamento_dt"] = df["Fechamento"].apply(_parse_data)
    if "Qtd Trans" in df.columns:
        df["Qtd Trans_num"] = pd.to_numeric(df["Qtd Trans"], errors="coerce").fillna(0).astype(int)
    return df


@st.cache_data(ttl=60)
def load_auditoria_fatura() -> pd.DataFrame:
    """Aba 'Auditoria Fatura' — apontamentos gerados pelo WF1 quando uma transação da fatura
    bate valor+data+pessoa com um lançamento já existente, mas em outro cartão do MESMO banco
    (ex: fatura é do Itaú Visa, mas o lançamento manual foi feito no Itaú Master). Não impede o
    insert da transação real — é só o sinal pra revisar e corrigir o cartão do lançamento antigo,
    ou confirmar que são duas compras diferentes por coincidência. Endurecido 11/08 (pendência
    antiga: dedupe batia só pelo banco, deixava passar cartão errado sem avisar)."""
    try:
        rows = _records_formatted("Auditoria Fatura")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["row_number"] = df.index + 2
    if "Valor" in df.columns:
        df["Valor_num"] = df["Valor"].apply(_parse_valor)
    if "Data Processamento" in df.columns:
        df["Data Processamento_dt"] = df["Data Processamento"].apply(_parse_data)
    return df


@st.cache_data(ttl=60)
def load_auditoria_lancamento() -> pd.DataFrame:
    """Aba 'Auditoria Lançamento' (17/09/2026) — espelho da Auditoria Fatura no sentido inverso:
    lançamentos feitos no Zap com Data Caixa = vencimento da fatura que NÃO casaram com nenhuma
    transação da fatura carregada. O WF1 grava com Situação = 'Provável mesma compra (valor
    diferente | dividida em 2 cobranças)' ou 'Não veio na fatura'. Regra Wesley 17/09: a fatura
    prevalece sobre o manual — o botão do painel cancela o manual ou marca 'aguardando'."""
    try:
        rows = _records_formatted("Auditoria Lançamento")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["row_number"] = df.index + 2
    if "Valor" in df.columns:
        df["Valor_num"] = df["Valor"].apply(_parse_valor)
    if "Data Processamento" in df.columns:
        df["Data Processamento_dt"] = df["Data Processamento"].apply(_parse_data)
    return df


def candidatos_zap(df_lanc: pd.DataFrame, cartao: str, pessoa: str, data_txt: str, valor: float,
                   tol_pct: float = 0.05, tol_dias: int = 3) -> pd.DataFrame:
    """Lançamentos MANUAIS (não vindos de carga de fatura) parecidos com uma transação da fatura:
    mesmo banco (1ª palavra do cartão), valor ±tol_pct (mín. R$ 1), data ±tol_dias. Serve pro botão
    '🔁 já lancei' da auditoria de cartão (cancela o manual duplicado — fatura prevalece)."""
    if df_lanc is None or df_lanc.empty:
        return pd.DataFrame()
    d = _parse_data(str(data_txt).strip())
    if pd.isna(d):
        return pd.DataFrame()
    banco = str(cartao or "").strip().lower().split(" ")[0]
    df = df_lanc.copy()
    msg = df["Mensagem Original"].astype(str)
    df = df[~msg.str.contains(r"\[fatura ", regex=True) & ~msg.str.contains("lote=")]
    df = df[df["Cartão"].astype(str).str.lower().str.strip().str.split(" ").str[0] == banco]
    if pessoa:
        df = df[df["Pessoa"].astype(str).str.strip().str.lower() == str(pessoa).strip().lower()]
    tol = max(1.0, abs(valor) * tol_pct)
    df = df[(df["Valor"] - valor).abs() <= tol]
    df = df[(df["Data_dt"] - d).abs() <= pd.Timedelta(days=tol_dias)]
    return df.sort_values("Data_dt")


def _merchant_key(desc: str) -> str:
    import re as _re
    d = str(desc or "").upper()
    d = _re.sub(r"\[.*?\]", "", d)
    d = _re.sub(r"\(\d+/\d+\)", "", d)
    d = _re.sub(r"[\*\.\-/()\[\]:,]", " ", d)
    d = _re.sub(r"\d+", "", d)
    d = _re.sub(r"\s+", " ", d).strip()
    return " ".join(d.split()[:2])


def despesas_novas(df_lanc: pd.DataFrame, df_rec: pd.DataFrame, ref: datetime = None,
                   dias_novo: int = 90, min_ocorr: int = 3, min_meses_rec: int = 3) -> dict:
    """Apontamento de despesas novas (pedido Wesley 17/09/2026, refinado 18/09):
    - 'novas': tipo de gasto que NÃO existia e PASSOU A SE REPETIR — 1ª aparição nos últimos
      `dias_novo` dias E (>= 2 meses distintos OU >= `min_ocorr` ocorrências). Compra pontual
      (Airbnb, protesto, um médico) fica de fora: isso se trata no lançamento. Traz a série por
      mês da compra ("quanto está pesando em cada mês") — ex.: carregador do carro.
    - 'virou_recorrente': chave em >= min_meses_rec meses distintos e SEM recorrente cadastrada.
    Chave de agrupamento = Subcategoria quando preenchida (semântica: 'Carregamento', 'Seguro'),
    senão as 2 primeiras palavras normalizadas da Descrição. Só despesas de consumo."""
    if df_lanc is None or df_lanc.empty:
        return {"novas": [], "virou_recorrente": []}
    ref = ref or datetime.now()
    sp = split_movimentos(df_lanc)
    d = sp["despesas"].copy()
    d = d[d["Data_dt"].notna() & (d["Valor"] > 0)]
    if d.empty:
        return {"novas": [], "virou_recorrente": []}

    def _chave(row):
        sub = str(row.get("Subcategoria", "") or "").strip()
        if sub and sub.upper() not in ("RD", "ESTORNADO"):
            return _merchant_key(sub)
        return _merchant_key(row.get("Descrição", ""))

    d["chave"] = d.apply(_chave, axis=1)
    d = d[d["chave"] != ""]
    d["ym"] = d["Data_dt"].dt.strftime("%Y-%m")
    meses = sorted(d["ym"].unique())[-3:]
    tokens_rec = set()
    if df_rec is not None and not df_rec.empty:
        for col in ("Descrição", "Subcategoria"):
            if col in df_rec.columns:
                for v in df_rec[col].astype(str):
                    tokens_rec.update(t for t in _merchant_key(v).split() if len(t) >= 4)

    def _cadastrada(chave):
        for t in chave.split():
            if len(t) < 4:
                continue
            for r in tokens_rec:
                if t.startswith(r) or r.startswith(t):
                    return True
        return False

    GENERICOS = {"ALMOÇO", "ALMOCO", "JANTAR", "LANCHE", "CAFÉ", "CAFE", "SUPERMERCADO", "PRESENTE", "PRESENTES",
                 "MEDICAMENTO", "MEDICAMENTOS", "FARMÁCIA", "FARMACIA", "PADARIA", "COMBUSTÍVEL", "COMBUSTIVEL",
                 "ESTACIONAMENTO", "UBER", "DL", "AMAZON", "OUTROS", "ROUPA", "ROUPAS", "MANUTENÇÃO", "MANUTENCAO",
                 "HOTEL", "VAREJÃO", "VAREJAO", "AÇAÍ", "ACAI", "DOCES", "SALÃO", "SALAO", "LAVAGEM", "ÁGUA", "AGUA",
                 "RESTAURANTE", "REATAURANTE", "IFOOD", "MERCADO", "BAR", "PIZZA", "PARQUE", "MÉDICO", "MEDICO", "CONSULTA",
                 "DENTISTA", "INGRESSO", "TROCA", "FESTA", "ANUIDADE", "CUECA"}
    # ocorrência = DATA DE COMPRA distinta (parcelas de uma compra só compartilham a data → contam 1)
    g = d.groupby("chave").agg(primeiro=("Data_dt", "min"), ultimo=("Data_dt", "max"), meses=("ym", "nunique"),
                               total=("Valor", "sum"), n=("Data_dt", "nunique"))
    novas = []
    for chave, row in g.iterrows():
        if (ref - row["primeiro"]).days > dias_novo or _cadastrada(chave):
            continue
        toks = chave.split()
        if not toks or toks[0] in GENERICOS:
            continue
        # repetição de verdade: 2+ meses distintos E 3+ compras em datas diferentes
        if not (row["meses"] >= 2 and row["n"] >= min_ocorr) or float(row["total"]) < 150:
            continue
        sub = d[d["chave"] == chave]
        serie = sub.groupby("ym")["Valor"].sum()
        novas.append({
            "Tipo de gasto": chave.title(),
            "Desde": row["primeiro"].strftime("%d/%m/%Y"),
            "Categoria": str(sub["Categoria"].mode().iloc[0]) if not sub["Categoria"].mode().empty else "",
            "Compras": int(row["n"]),
            "Média/mês": round(float(row["total"]) / max(1, int(row["meses"])), 2),
            **{m: round(float(serie.get(m, 0.0)), 2) for m in meses},
            "Total": round(float(row["total"]), 2),
        })
    novas.sort(key=lambda x: -x["Média/mês"])
    rec = []
    gr = g[g["meses"] >= min_meses_rec]
    for chave, row in gr.iterrows():
        toks = chave.split()
        if not toks or toks[0] in GENERICOS or _cadastrada(chave):
            continue
        rec.append({"Tipo de gasto": chave.title(), "Meses": int(row["meses"]), "Média/mês": round(float(row["total"]) / int(row["meses"]), 2),
                    "Lançamentos": int(row["n"])})
    rec.sort(key=lambda x: -x["Média/mês"])
    return {"novas": novas[:20], "virou_recorrente": rec[:20]}


@st.cache_data(ttl=60)
def load_bens() -> pd.DataFrame:
    """Aba Bens — patrimônio real (imóveis, veículos). Linhas Status=Ativo com Valor de Mercado."""
    try:
        rows = _records_formatted("Bens")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ("Custo Aquisição", "Valor de Mercado", "Saldo Devedor", "Renda Mensal", "Custo Mensal"):
        if c in df.columns:
            df[c] = df[c].apply(_parse_valor)
    if "Status" in df.columns:
        df = df[df["Status"].astype(str).str.strip().str.lower() == "ativo"].copy()
    return df


def patrimonio_imobilizado(df_bens: pd.DataFrame) -> dict:
    """Equity dos bens (mercado − saldo devedor), total e split Uso × Investimento.
    Bens sem Valor de Mercado preenchido não contam (evita nº fictício)."""
    out = {"total": 0.0, "uso": 0.0, "investimento": 0.0, "n_avaliados": 0, "n_pendentes": 0}
    if df_bens is None or df_bens.empty or "Valor de Mercado" not in df_bens.columns:
        return out
    for _, r in df_bens.iterrows():
        vm = float(r.get("Valor de Mercado", 0) or 0)
        if vm <= 0:
            out["n_pendentes"] += 1
            continue
        eq = vm - float(r.get("Saldo Devedor", 0) or 0)
        out["total"] += eq
        chave = "investimento" if str(r.get("Finalidade", "")).strip().lower().startswith("invest") else "uso"
        out[chave] += eq
        out["n_avaliados"] += 1
    return out


@st.cache_data(ttl=60)
def load_ap_claudio_aportes() -> pd.DataFrame:
    """Aba 'AP Claudio Aportes' — fluxo de caixa real do investimento (agrupado por data
    de pagamento), fonte pro cálculo de custo de capital no dossiê do AP 501."""
    try:
        rows = _records_formatted("AP Claudio Aportes")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["Valor Pago"] = df["Valor Pago"].apply(_parse_valor)
    df["Data_dt"] = df["Data"].apply(_parse_data)
    return df


def custo_capital_corrigido(df_aportes: pd.DataFrame, taxa_aa: float, data_ref: datetime) -> float:
    """Corrige cada aporte da data de pagamento até data_ref, capitalização diária composta
    (mesma fórmula do controle manual: fator = (1+taxa)^(dias/365)). Representa quanto esse
    dinheiro valeria hoje se tivesse rendido a taxa_aa em vez de ter sido investido no imóvel —
    é o preço mínimo de venda pra não perder dinheiro em termos reais (visão gerencial, não fiscal)."""
    if df_aportes is None or df_aportes.empty:
        return 0.0
    total = 0.0
    for _, r in df_aportes.iterrows():
        d = r.get("Data_dt")
        v = float(r.get("Valor Pago", 0) or 0)
        if pd.isna(d) or v == 0:
            continue
        dias = (data_ref - d).days
        fator = (1 + taxa_aa) ** (dias / 365)
        total += v * fator
    return total


# Mútuo de sócio à Empresta — recebível de prazo incerto (pago conforme caixa da empresa
# permitir). A posição oficial vem do card do sistema da Empresta (print do Wesley), que
# corrige o mútuo pelo CDI desde jul/2026; entre um print e outro, o painel espelha essa
# correção com o proxy abaixo a partir da data da posição. NÃO é Investível (sem liquidez
# de banco) nem Imobilizado (não é bem físico) — bucket "A Receber".
MUTUO_EMPRESTA_SALDO_BASE = 236_633.0  # saldo no sistema da Empresta na data-base
MUTUO_EMPRESTA_DATA_BASE = datetime(2026, 8, 28)
MUTUO_EMPRESTA_APORTADO = 355_648.0    # total aportado (posição da data-base)
MUTUO_EMPRESTA_RECEBIDO = 374_690.0    # total recebido (posição da data-base)
MUTUO_EMPRESTA_RENDIMENTO = 255_675.0  # rendimento acumulado (posição da data-base)
MUTUO_EMPRESTA_PRIMEIRO_APORTE = datetime(2026, 5, 31)  # como exibido no card da Empresta
TAXA_CDI_MUTUO = 0.11  # proxy do CDI usado entre prints — ajustar conforme taxa vigente


# Sítio — ITCD regularizado pelo Wesley (cartório + parcelas + CDA de protesto por rompimento do
# parcelamento), reembolsável na venda do sítio. Valor fixo (sem correção — ao contrário
# do mútuo, não tem taxa combinada). Racional completo: Pagamentos Sítio/ANALISE_PROTESTO_ITCD_11-08.md
#
# SÍTIO VENDIDO — compromisso de compra e venda assinado via Clicksign em 08-09/10/2026 (última
# assinatura 09/10 11h02). Preço R$950.000: R$350.000 no ato (sinal) + R$600.000 na escritura,
# prazo máximo de 30 dias pra lavratura (até ~07/11/2026). Todo o dinheiro vai pra conta da mãe
# (Maria da Conceição, Mercantil) — decisão da família (16/09): não rateia entre os irmãos, vira
# apartamento pra ela. Por isso o sítio NÃO entra como bem nem a cota de 1/8 entra como receita;
# o único efeito patrimonial pro Wesley é o reembolso abaixo, a acertar com a mãe.
# Contrato assinado em Pagamentos Sítio/CONTRATO VENDA SITIO - ASSINADO Clicksign 08-10-2026.pdf
SITIO_VENDA_DATA = datetime(2026, 10, 8)        # data do instrumento (Divinópolis, 08/10/2026)
SITIO_VENDA_VALOR = 950_000.0
SITIO_VENDA_SINAL = 350_000.0                   # pago no ato da assinatura, conta da mãe
SITIO_VENDA_ESCRITURA = 600_000.0               # pago na escritura pública definitiva
SITIO_ESCRITURA_PRAZO = datetime(2026, 11, 7)   # 30 dias da assinatura (cláusula 10)
# Escritura pública lavrada em 04/11/2026 (Santo Antônio dos Campos, matrícula 11.517 do 2º RI de
# Divinópolis) — minuta do cartório em Pagamentos Sítio/ESCRITURA SITIO - minuta cartorio 04-11-2026.
# A escritura declara R$750.000 à vista (não os R$950.000 do contrato); o painel segue mostrando o
# contrato, que é o que a mãe recebeu. Divergência a tratar com o contador (STATUS.md do sítio).
SITIO_ESCRITURA_DATA = datetime(2026, 11, 4)    # data da lavratura (dentro do prazo)
SITIO_JA_PAGO = 20_444.84  # cartório (2 inventários) + parcelas ITCD Nov/25-Fev/26, aba "Custo Sítio" linha 26
SITIO_PAGAMENTO_PENDENTE = 7_802.44  # CDA Wesley (BH) — pago em 12/08/26 (confirmado)
SITIO_PREJUIZO_4 = 11_588.20  # custas de protesto + estimativa de rompimento, dos 4 herdeiros — assumido pelo Wesley
SITIO_A_RECEBER = SITIO_JA_PAGO + SITIO_PAGAMENTO_PENDENTE - SITIO_PREJUIZO_4  # R$16.659,08 (valor do acerto)
# Reembolso RECEBIDO em 13/11/2026 (Zap "16659,08 recebimento impostos Sítio"; planilha L3444, Receita ·
# Outras Receitas · Sítio). A partir daí o sítio não é mais recebível: saldo a receber = 0 e o valor
# entra no caixa/receita de nov/26 pela própria planilha. Confirmado pelo Wesley em 02/12/2026.
SITIO_REEMBOLSO_RECEBIDO_DATA = datetime(2026, 11, 13)
SITIO_SALDO_A_RECEBER = 0.0


def mutuo_recebido_apos_base(df_lanc: pd.DataFrame) -> float:
    """Recebimentos parciais do mútuo lançados na planilha DEPOIS da data-base do print
    (Tipo=Investimento, Subcategoria='Mútuo Empresta', valor NEGATIVO = dinheiro que voltou).
    Decisão Wesley 17/09/2026: pagamento parcial do mútuo abate o investimento (não é receita)
    e o fluxo fica anotado linha a linha. Retorna valor positivo (total recebido)."""
    if df_lanc is None or df_lanc.empty or "Subcategoria" not in df_lanc.columns:
        return 0.0
    m = df_lanc[
        (df_lanc["Subcategoria"].astype(str).str.strip().str.lower() == "mútuo empresta")
        & (df_lanc["Tipo"].astype(str).str.strip().str.lower() == "investimento")
        & (df_lanc["Data_dt"] > MUTUO_EMPRESTA_DATA_BASE)
        & (df_lanc["Valor"] < 0)
    ]
    return float(-m["Valor"].sum()) if not m.empty else 0.0


def mutuo_empresta_hoje(df_lanc: pd.DataFrame = None) -> float:
    """Saldo do mútuo hoje = posição da data-base corrigida pelo CDI − recebimentos posteriores."""
    df = pd.DataFrame([{"Valor Pago": MUTUO_EMPRESTA_SALDO_BASE, "Data_dt": MUTUO_EMPRESTA_DATA_BASE}])
    corrigido = custo_capital_corrigido(df, TAXA_CDI_MUTUO, datetime.now())
    return corrigido - mutuo_recebido_apos_base(df_lanc)


def valor_a_receber_hoje(df_lanc: pd.DataFrame = None) -> float:
    """Soma dos recebíveis de prazo incerto: mútuo Empresta (corrigido pelo CDI, líquido dos
    recebimentos parciais lançados) + saldo do sítio (0 desde 13/11/26 — reembolso recebido, L3444)."""
    return mutuo_empresta_hoje(df_lanc) + SITIO_SALDO_A_RECEBER


# Caixa da Pelada de Futevôlei — dinheiro da galera (mensalidades + avulsos) que passa pela
# gestão do Wesley, NÃO é patrimônio dele. Fica só como apontamento informativo (decisão 11/08).
PELADA_SHEET_ID = "1aGiTGqU7DwUsE6maNF_WX-KsiSCOU6Tg-ViZWg9dpaY"
PELADA_GID_HISTORICO = 0
PELADA_GID_LANCAMENTOS = 786788221


@st.cache_data(ttl=300)
def caixa_pelada_atual() -> dict:
    """Saldo atual do caixa da pelada, calculado igual ao dashboard n8n
    (Pelada_Dashboard_n8n_import.json): saldo base = SaldoFim do último mês na aba Histórico,
    + lançamentos da aba Lançamentos desde então (Mensal/Avulso somam, Despesa subtrai;
    Festa vira fundo separado, não entra no operacional). Planilha pública (CSV export),
    sem credencial — mesma fonte usada pelo projeto Pelada Futevôlei."""
    import csv
    import io
    import urllib.request

    def _get_csv(gid):
        url = f"https://docs.google.com/spreadsheets/d/{PELADA_SHEET_ID}/export?format=csv&gid={gid}"
        with urllib.request.urlopen(url, timeout=10) as resp:
            return list(csv.DictReader(io.StringIO(resp.read().decode("utf-8"))))

    def _v(s):
        s = str(s).replace(".", "").replace(",", ".")
        try:
            return float(s)
        except ValueError:
            return 0.0

    try:
        hist = _get_csv(PELADA_GID_HISTORICO)
        lanc = _get_csv(PELADA_GID_LANCAMENTOS)
    except Exception:
        return {"operacional": 0.0, "festa": 0.0, "ok": False}

    if not hist:
        return {"operacional": 0.0, "festa": 0.0, "ok": False}

    op = _v(hist[-1].get("SaldoFim", 0))
    festa = 0.0
    for r in lanc:
        tipo = str(r.get("Tipo", "")).strip()
        v = _v(r.get("Valor", 0))
        if tipo == "Festa":
            festa += v
        elif tipo == "Despesa":
            op -= v
        else:
            op += v
    return {"operacional": op, "festa": festa, "ok": True}


@st.cache_data(ttl=60)
def load_bens_snapshots() -> pd.DataFrame:
    try:
        rows = _records_formatted("Bens Snapshots")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ("Valor de Mercado", "Saldo Devedor"):
        if c in df.columns:
            df[c] = df[c].apply(_parse_valor)
    if "Data" in df.columns:
        df["Data_dt"] = df["Data"].apply(_parse_data)
    return df


@st.cache_data(ttl=60)
def load_saldo_investido() -> pd.DataFrame:
    try:
        rows = _records_formatted("Saldo Investido")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    if "Saldo Total" in df.columns:
        df["Saldo Total"] = df["Saldo Total"].apply(_parse_valor)
    if "Aportado no Mês" in df.columns:
        df["Aportado no Mês"] = df["Aportado no Mês"].apply(_parse_valor)
    if "Rendimento Calc" in df.columns:
        df["Rendimento Calc"] = df["Rendimento Calc"].apply(_parse_valor)
    if "Data Snapshot" in df.columns:
        df["Data Snapshot_dt"] = df["Data Snapshot"].apply(_parse_data)
    return df


def saldo_estocado_atual(df_saldo: pd.DataFrame) -> dict:
    """Retorna {pessoa: saldo_total} somando o ÚLTIMO snapshot de cada conta (Pessoa · banco [· papel]).
    Snapshots de bancos diferentes chegam em datas diferentes (print por print) —
    pegar só 'a data mais recente' descartava os bancos que não vieram naquele dia."""
    if df_saldo.empty or "Pessoa" not in df_saldo.columns:
        return {}
    out = {}
    tem_data = "Data Snapshot_dt" in df_saldo.columns
    tem_mod = "Modalidade" in df_saldo.columns
    for pessoa, grupo in df_saldo.groupby("Pessoa"):
        if grupo.empty or "Saldo Total" not in grupo.columns:
            continue
        g = grupo.sort_values("Data Snapshot_dt", ascending=False) if tem_data else grupo
        if tem_mod:
            g = g.assign(_conta=_chave_conta(g))  # Pessoa · banco [· papel] (13/10: ações = 1 linha por papel)
            ultimo_por_mod = g.drop_duplicates(subset=["_conta"], keep="first")
        else:
            ultimo_por_mod = g.head(1)
        out[pessoa] = float(ultimo_por_mod["Saldo Total"].sum())
    return out


# ============================================================================
# Helpers de classificação (Investimento, Despesa real, Receita)
# ============================================================================

CAT_INVESTIMENTO = "Investimentos"  # modelo temporário; quando WF1 suportar Tipo='Investimento', mudar pra filtro Tipo


def is_investimento(row) -> bool:
    """Investimento = aplicação de patrimônio (não consumo). Cobre:
    - Tipo='Investimento' (modelo novo, aporte via Zap CDB/Tesouro)
    - Categoria 'Investimentos' (Plínio, financeiro)
    - Categoria 'Investimentos em Imóvel' (entrada/aporte imobiliário) — junta no mesmo balde (16/06)
    NÃO confundir com 'Outros Imóveis' (IPTU/condomínio = despesa recorrente)."""
    tipo = str(row.get("Tipo", "")).strip().lower()
    cat = str(row.get("Categoria", "")).strip().lower()
    return tipo == "investimento" or cat.startswith("investiment")


def is_pagamento_fatura(row) -> bool:
    """Pagamento de fatura = transferência conta→cartão, NÃO consumo.
    As compras individuais da fatura já representam o gasto (com categoria + Data Caixa
    = vencimento). Contar o pagamento separado DUPLICA o valor. Por isso é excluído
    dos totais de despesa, igual ao investimento. (descoberto 16/06/2026)"""
    tipo = str(row.get("Tipo", "")).strip().lower()
    if tipo != "despesa":
        return False
    desc = str(row.get("Descrição", "")).strip().lower()
    return ("pagamento" in desc and "fatura" in desc)


def is_rd(row) -> bool:
    """RD = gasto corporativo reembolsável pela empresa (Subcategoria='RD') e o
    respectivo reembolso. NEUTRO no consumo/tetos/livre — afeta só o caixa e a
    auditoria gasto×reembolso (decisão Wesley 13/07)."""
    return str(row.get("Subcategoria", "")).strip().upper() == "RD"


def split_movimentos(df: pd.DataFrame) -> dict:
    """Separa em receitas, despesas reais (sem investimento, sem pagamento de fatura
    e sem RD) e aportes. RD sai dos dois lados (gasto E reembolso) — neutro.
    Subcategoria 'ESTORNADO' (par cobrança+estorno que se anula) também é neutra —
    não é custo nem receita, só rastro auditável (decisão Wesley 21/08)."""
    if df.empty:
        return {"receitas": df, "despesas": df, "aportes": df, "pagamentos": df, "rd": df}
    mask_inv = df.apply(is_investimento, axis=1)
    mask_pgto = df.apply(is_pagamento_fatura, axis=1)
    mask_rd = df.apply(is_rd, axis=1)
    mask_est = df.get("Subcategoria", pd.Series("", index=df.index)).astype(str).str.strip().str.upper() == "ESTORNADO"
    mask_rec = (df["Tipo"].astype(str).str.strip().str.lower() == "receita") & (~mask_rd) & (~mask_est)
    mask_desp = (df["Tipo"].astype(str).str.strip().str.lower() == "despesa") & (~mask_inv) & (~mask_pgto) & (~mask_rd) & (~mask_est)
    return {
        "receitas": df[mask_rec].copy(),
        "despesas": df[mask_desp].copy(),
        "aportes": df[mask_inv].copy(),
        "pagamentos": df[mask_pgto].copy(),
        "rd": df[mask_rd].copy(),
    }


def aportes_historico(df_lanc: pd.DataFrame, n_meses: int = 12) -> pd.DataFrame:
    """Histórico de aportes (Investimento) por mês + pessoa pros últimos n_meses."""
    if df_lanc.empty:
        return pd.DataFrame()
    aportes = df_lanc[df_lanc.apply(is_investimento, axis=1)].copy() if not df_lanc.empty else pd.DataFrame()
    if aportes.empty:
        return aportes
    if "Competência" in aportes.columns:
        agrupado = aportes.groupby(["Competência", "Pessoa"])["Valor"].sum().reset_index()
        return agrupado
    return aportes


def _lancamentos_da_fatura(cartao_str: str, mes_ref: str, df_lanc: pd.DataFrame, vencimento: str = None) -> pd.DataFrame:
    """Lançamentos de crédito que pertencem a uma fatura.

    Chave correta: Data Caixa ≈ Vencimento da fatura (o WF1 calcula Data Caixa
    pelo ciclo do cartão exatamente pra isso). Competência NÃO serve — a fatura
    de junho carrega compras de maio (lição de 11/06: rateio não batia).
    Tolerância de ±6 dias: vencimento nominal em fim de semana desloca pro dia
    útil no PDF do banco (lição de 12/08: 08/08 era sábado, PDF dizia 10/08 e a
    igualdade exata de string zerava a conciliação inteira).
    Fallback por competência só quando o vencimento não é informado.
    """
    if df_lanc.empty or "Cartão" not in df_lanc.columns:
        return pd.DataFrame()
    primeira = cartao_str.split()[0] if cartao_str else ""
    if not primeira:
        return pd.DataFrame()
    _cart_norm = df_lanc["Cartão"].astype(str).str.lower().str.strip()
    _alvo = cartao_str.lower().strip()
    _eh_credito = df_lanc["Forma Pgto"].astype(str).str.lower().str.contains("crédito|credito", na=False, regex=True)
    # label exato + rótulos LEGADO curtos (<3 palavras, ex. 'XP Wesley'). O contains por
    # 1ª palavra puro fazia os dois Santander da Sabrina (rótulos antigos '… 2' e '… 0064', unificados em 18/09/2026) dividirem os
    # MESMOS lançamentos — cada fatura pendente contava tudo de novo (bug 21/08: R$ 404
    # virava R$ 808 na projeção). Rótulo completo de OUTRO cartão nunca entra.
    _legado = _cart_norm.str.contains(primeira.lower(), na=False) & (
        _cart_norm.str.split().str.len() < 3
    )
    base = df_lanc[((_cart_norm == _alvo) | _legado) & _eh_credito]
    if vencimento:
        venc_dt = pd.to_datetime(str(vencimento).strip(), format="%d/%m/%Y", errors="coerce")
        if pd.isna(venc_dt):
            return base[base["Data Caixa"].astype(str).str.strip() == str(vencimento).strip()]
        dc_dt = pd.to_datetime(base["Data Caixa"].astype(str).str.strip(), format="%d/%m/%Y", errors="coerce")
        return base[(dc_dt - venc_dt).abs().dt.days <= 6]
    if mes_ref:
        return base[base["Competência"] == mes_ref]
    return pd.DataFrame()


def fatura_estimada(cartao_str: str, mes_ref: str, df_lanc: pd.DataFrame, vencimento: str = None) -> tuple:
    """Retorna (valor_estimado, qtd_lancamentos) pra uma fatura ainda não carregada."""
    sub = _lancamentos_da_fatura(cartao_str, mes_ref, df_lanc, vencimento)
    if sub.empty:
        return (0.0, 0)
    return (float(sub["Valor"].sum()), len(sub))


def fatura_split_pessoa(cartao_str: str, mes_ref: str, df_lanc: pd.DataFrame, vencimento: str = None) -> dict:
    """Rateio do consumo da fatura por pessoa (cartão único com portadores múltiplos, ex.: XP Visa).
    Retorna {pessoa: total}.

    ATENÇÃO: pra fatura CARREGADA o rateio exato exige que a carga marque as
    duplicatas com o lote hash (pendente no WF1) — até lá esse rateio é
    aproximação pelos lançamentos com Data Caixa == Vencimento."""
    sub = _lancamentos_da_fatura(cartao_str, mes_ref, df_lanc, vencimento)
    if sub.empty or "Pessoa" not in sub.columns:
        return {}
    return sub.groupby("Pessoa")["Valor"].sum().sort_values(ascending=False).to_dict()


# ============================================================================
# Auditoria de Contas Fixas (Recorrentes) vs Lançamentos
# ============================================================================

# Categorias da aba Recorrentes que são RECEITAS (não viram conta fixa pra auditar)
CATEGORIAS_RECEITA = {
    "salário wesley", "salario wesley", "salário sabrina", "salario sabrina",
    "pró-labore", "pro-labore", "pro labore",
    "freelance", "freelance/extra", "freelance extra",
    "rendimentos",
    "outras receitas",
}


def _norm(s: str) -> str:
    import unicodedata
    s = str(s or "").strip().lower()
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def _comp_key(c):
    """MM/YYYY → chave ordenável (YYYYMM); None se inválido."""
    try:
        m, y = str(c).strip().split("/")
        return int(y) * 100 + int(m)
    except Exception:
        return None


def _recorrentes_despesa(df_rec: pd.DataFrame, competencia: str = None) -> pd.DataFrame:
    """Filtra recorrentes ativas que sejam despesa (exclui categorias de receita).

    Vigência (16/07): coluna `Fim` (MM/YYYY) marca a ÚLTIMA competência da conta —
    ex: Doação Sergio Fim=07/2026 conta em julho e some de agosto em diante.
    Vigência (21/07): coluna `Início` (MM/YYYY) marca a PRIMEIRA competência —
    ex: Parcela BYD Início=08/2026 só passa a contar em agosto."""
    if df_rec.empty:
        return df_rec
    ativas = df_rec[df_rec.get("Ativo_bool", False)].copy() if "Ativo_bool" in df_rec.columns else df_rec.copy()
    if ativas.empty:
        return ativas
    if competencia:
        alvo = _comp_key(competencia)
        if alvo and "Fim" in ativas.columns:
            mask = ativas["Fim"].apply(lambda f: (_comp_key(f) is None) or (_comp_key(f) >= alvo))
            ativas = ativas[mask]
        if alvo and "Início" in ativas.columns:
            mask = ativas["Início"].apply(lambda i: (_comp_key(i) is None) or (_comp_key(i) <= alvo))
            ativas = ativas[mask]
    cat_lower = ativas["Categoria"].astype(str).str.strip().str.lower()
    return ativas[~cat_lower.isin(CATEGORIAS_RECEITA)].copy()


_STOP_REC = {"para", "com", "theo", "arthur", "wesley", "sabrina", "mensal", "conta", "pagamento", "clube", "vista"}


def _toks_rec(s) -> set:
    """Tokens significativos (>=4 letras, sem stopwords) de um texto, normalizado sem acento."""
    import re
    return {t for t in re.split(r"[^a-z0-9]+", _norm(s)) if len(t) >= 4 and t not in _STOP_REC}


def _num_rec(v) -> float:
    """Converte valor BR ('R$ 1.234,56') ou numérico em float."""
    v = str(v).replace("R$", "").replace(" ", "").strip()
    if not v:
        return 0.0
    if "," in v:
        v = v.replace(".", "").replace(",", ".")
    try:
        return float(v)
    except Exception:
        return 0.0


def _emparelhar_recorrentes(df_desp: pd.DataFrame, df_rec: pd.DataFrame, competencia: str = None) -> dict:
    """Empareiha cada recorrente ATIVA (despesa) com no máx. 1 lançamento de despesa.

    Casamento ROBUSTO multi-sinal (não depende de descrição exata nem de data): exige
    valor ±20% E (token de descrição compartilhado OU mesma categoria), pontua token > categoria,
    e resolve por MELHOR PAR GLOBAL com consumo único. Casa descrições divergentes
    (Empregada Ceiça↔Salário Doméstica, Cemig↔Energia, Pelada Futvolei↔Futevôlei) e desambigua
    quase-duplicados (Futebol Academia↔Escola Futebol Galo vs Futebol PecBol↔Futebol Theo PecBol).

    Retorna {índice_no_df_rec_ativas: índice_no_df_desp} — só recorrentes que casaram.
    """
    rec_ativas = _recorrentes_despesa(df_rec, competencia)
    if df_desp is None or df_desp.empty or rec_ativas.empty:
        return {}
    col_desc = next((c for c in ("Descrição", "Descricao", "Item", "Nome") if c in rec_ativas.columns), None)
    desp = df_desp[df_desp["Tipo"].astype(str).str.lower() == "despesa"] if "Tipo" in df_desp.columns else df_desp
    lanc = [(i, _toks_rec(r.get("Descrição", "")), _norm(r.get("Categoria", "")), _num_rec(r.get("Valor", 0)))
            for i, r in desp.iterrows()]
    recs = [(j, _num_rec(r.get("Valor", 0)), _norm(r.get("Categoria", "")),
             (_toks_rec(r.get(col_desc, "")) if col_desc else set())
             | _toks_rec(r.get("Subcategoria", "")))  # subcat vira token (Cemig+Energia, Claro+Internet)
            for j, r in rec_ativas.iterrows()]
    # 18/09/2026: NOME antes de VALOR. Com o esperado virando média móvel, um item qualquer da mesma
    # categoria com valor "coincidente" (±3%) roubava o par da conta certa cujo valor mudou (Pelada
    # 270→370 casou com um Lazer de 304,70). Agora: par por TOKEN de descrição (até ±60% do valor)
    # sempre vence par só por categoria (±3%, valor quase exato); dentro de cada grupo, o mais
    # próximo em valor vence; melhor par global com consumo único.
    pares = []
    for ri, (_j, rval, rcat, rtoks) in enumerate(recs):
        if rval <= 0:
            continue
        for li, (_i, ltoks, lcat, lval) in enumerate(lanc):
            diff = abs(lval - rval)
            shared = len(rtoks & ltoks)
            cat_ok = bool(rcat) and rcat == lcat
            if shared >= 1 and diff <= rval * 0.60:
                pares.append((1000 + shared * 100 + (10 if cat_ok else 0) + (20 - 20 * diff / (rval * 0.60)), ri, li))
            elif shared == 0 and cat_ok and diff <= rval * 0.03:
                pares.append((100 + (20 - 20 * diff / (rval * 0.03)), ri, li))
    pares.sort(key=lambda p: p[0], reverse=True)
    r_used, l_used, mp = set(), set(), {}
    for _score, ri, li in pares:
        if ri in r_used or li in l_used:
            continue
        r_used.add(ri)
        l_used.add(li)
        mp[recs[ri][0]] = lanc[li][0]
    return mp


@st.cache_data(ttl=60)
def evolucao_fixas(df_lanc: pd.DataFrame, df_rec: pd.DataFrame, ano: str) -> dict:
    """Evolução das contas fixas: recorrente × mês do ano (competência), com o valor PAGO
    (lançamento casado pelo mesmo pareamento do card Contas fixas — `_emparelhar_recorrentes`)
    e o valor ESPERADO do cadastro. Meses futuros (ano corrente) ficam fora; o mês corrente é
    marcado `em_curso`. Aprovado pelo Wesley em 08/09/2026 (mockup "Contas fixas · evolução").

    Retorna {meses, labels, em_curso, contas:[{nome, categoria, esperado, vals{mes: v|None}, vigente[mes]}],
             tot_pago, tot_esp, n_pago, n_vig}.
    """
    hoje = datetime.now()
    ultimo = 12 if str(ano) != str(hoje.year) else hoje.month
    meses = [f"{m:02d}/{ano}" for m in range(1, ultimo + 1)]
    contas: dict = {}
    if df_rec is None or df_rec.empty:
        return {"meses": meses, "labels": [], "em_curso": None, "contas": [], "tot_pago": {}, "tot_esp": {}, "n_pago": {}, "n_vig": {}}
    col_desc = next((c for c in ("Descrição", "Descricao", "Item", "Nome") if c in df_rec.columns), "Descrição")
    for comp in meses:
        mes = df_lanc[df_lanc["Competência"].astype(str) == comp] if "Competência" in df_lanc.columns else df_lanc.iloc[0:0]
        ra = _recorrentes_despesa(df_rec, comp)
        mp = _emparelhar_recorrentes(mes, df_rec, comp) if not mes.empty else {}
        for j, r in ra.iterrows():
            nome = str(r.get(col_desc, "")).strip()
            c = contas.setdefault(nome, {"nome": nome, "categoria": str(r.get("Categoria", "")), "esperado": _num_rec(r.get("Valor", 0)), "vals": {}, "vigente": []})
            c["vigente"].append(comp)
            c["vals"][comp] = float(mes.loc[mp[j], "Valor"]) if j in mp else None
    lista = sorted(contas.values(), key=lambda c: -c["esperado"])
    tot_pago = {m: sum((c["vals"].get(m) or 0.0) for c in lista if m in c["vals"]) for m in meses}
    tot_esp = {m: sum(c["esperado"] for c in lista if m in c["vals"]) for m in meses}
    n_pago = {m: sum(1 for c in lista if c["vals"].get(m) is not None) for m in meses}
    n_vig = {m: sum(1 for c in lista if m in c["vals"]) for m in meses}
    em_curso = meses[-1] if str(ano) == str(hoje.year) else None
    return {"meses": meses, "labels": [m[:2] for m in meses], "em_curso": em_curso, "contas": lista,
            "tot_pago": tot_pago, "tot_esp": tot_esp, "n_pago": n_pago, "n_vig": n_vig}


def _pool_fixas(df_lanc: pd.DataFrame, competencia: str) -> pd.DataFrame:
    """Lançamentos que podem pagar uma conta fixa na competência: despesas de consumo + linhas
    Tipo=Despesa do balde investimento (parcela de acordo/financiamento de imóvel, 11/09/2026).
    Por COMPETÊNCIA (14/07): fixa paga no cartão (caixa mês seguinte) conta como paga."""
    if df_lanc is None or df_lanc.empty:
        return pd.DataFrame()
    lanc_mes = df_lanc[df_lanc["Competência"] == competencia] if "Competência" in df_lanc.columns else df_lanc
    # 18/10/2026 (Wesley): conta fixa pareia SÓ por competência. A fatura carregada/paga serve pra
    # validar o que já foi lançado no mês anterior (e corrigir cartão) — nunca pra baixar a conta
    # fixa do mês seguinte, que ainda vai ser paga. (Revoga o atalho de 21/09 que aceitava compra no
    # cartão pelo mês de vencimento da fatura: a Anthropic de 17/09, na fatura de 08/10, baixava
    # setembro E outubro. Efeito colateral aceito: assinatura de cartão fica Pendente/Atrasada até
    # ser lançada no Zap ou a fatura do mês seguinte chegar.)
    _sp = split_movimentos(lanc_mes)
    _inv_desp = _sp["aportes"]
    if not _inv_desp.empty and "Tipo" in _inv_desp.columns:
        _inv_desp = _inv_desp[_inv_desp["Tipo"].astype(str).str.strip().str.lower() == "despesa"]
    return pd.concat([_sp["despesas"], _inv_desp]) if not _inv_desp.empty else _sp["despesas"]


def _comp_anterior(competencia: str, k: int) -> str:
    m, y = competencia.split("/")
    m, y = int(m), int(y)
    m -= k
    while m <= 0:
        m += 12
        y -= 1
    return f"{m:02d}/{y}"


def media_movel_fixas(df_lanc: pd.DataFrame, df_rec: pd.DataFrame, competencia: str, n_meses: int = 3) -> dict:
    """Média móvel do que foi PAGO em cada recorrente nas `n_meses` competências anteriores
    (só meses em que casou). Retorna {índice em df_rec: (média, nº de meses usados)}."""
    vals = {}
    if df_rec is None or df_rec.empty or df_lanc is None or df_lanc.empty:
        return vals
    for k in range(1, n_meses + 1):
        comp = _comp_anterior(competencia, k)
        pool = _pool_fixas(df_lanc, comp)
        if pool.empty:
            continue
        emp = _emparelhar_recorrentes(pool, df_rec, comp)
        for ridx, li in emp.items():
            v = float(pool.loc[li, "Valor"] or 0)
            if v > 0:
                vals.setdefault(ridx, []).append(v)
    return {r: (round(sum(v) / len(v), 2), len(v)) for r, v in vals.items()}


def auditar_contas_fixas(df_lanc: pd.DataFrame, df_rec: pd.DataFrame, competencia: str) -> pd.DataFrame:
    """Retorna DataFrame com 1 linha por recorrente ATIVA, status do mês.

    Status: 'Paga' / 'Pendente' / 'Atrasada' (Pendente se ainda há prazo, Atrasada se Dia Cobrança já passou).

    Match: descrição da recorrente (normalizada, substring) bate com descrição do lançamento + categoria.
    """
    if df_rec.empty:
        return pd.DataFrame()

    rec_ativas = _recorrentes_despesa(df_rec, competencia)
    if rec_ativas.empty:
        return pd.DataFrame()

    lanc_mes = _pool_fixas(df_lanc, competencia)

    # 18/09/2026 (Wesley): o ESPERADO de cada conta fixa é a MÉDIA MÓVEL dos últimos 3 meses pagos,
    # não o valor cadastrado — assim a diferença que aparece no lançamento é contra o que se vem
    # pagando de fato. O cadastro fica como fallback (conta nova, sem histórico) e como referência.
    _mm = media_movel_fixas(df_lanc, df_rec, competencia, n_meses=3)
    df_rec_adj = df_rec.copy()
    for _ridx, (_media, _n) in _mm.items():
        if _n >= 1 and _media > 0 and _ridx in df_rec_adj.index:
            df_rec_adj.loc[_ridx, "Valor"] = f"{_media:.2f}"

    try:
        m, y = competencia.split("/")
        m, y = int(m), int(y)
    except Exception:
        m, y = datetime.now().month, datetime.now().year

    hoje = datetime.now()
    eh_mes_corrente = (hoje.month == m and hoje.year == y)
    dia_hoje = hoje.day if eh_mes_corrente else 31  # se mês passado, considera "fim do mês"

    emparelhamento = _emparelhar_recorrentes(lanc_mes, df_rec_adj, competencia)
    out_rows = []
    for ridx, rec in rec_ativas.iterrows():
        desc_rec = str(rec.get("Descrição") or rec.get("Descricao") or rec.get("Item") or rec.get("Nome") or "").strip()
        cat_rec = str(rec.get("Categoria", "")).strip()
        pessoa_rec = str(rec.get("Pessoa", "")).strip()
        valor_cad = float(rec.get("Valor", 0) or 0)
        _media, _n = _mm.get(ridx, (0.0, 0))
        valor_esp = float(_media) if (_n >= 1 and _media > 0) else valor_cad
        try:
            dia_cobranca = int(rec.get("Dia Cobrança") or rec.get("Dia") or 0)
        except Exception:
            dia_cobranca = 0

        # Match robusto multi-sinal (valor ±20% + token de descrição ou categoria, melhor par global)
        match = lanc_mes.loc[emparelhamento[ridx]] if ridx in emparelhamento else None

        if match is not None:
            status = "Paga"
            data_pagamento = match.get("Data Caixa") or match.get("Data")
            valor_pago = float(match.get("Valor", 0) or 0)
            pessoa_pagou = str(match.get("Pessoa", "")).strip()
        else:
            data_pagamento = None
            valor_pago = 0.0
            pessoa_pagou = ""
            if dia_cobranca > 0 and dia_cobranca < dia_hoje:
                status = "Atrasada"
            else:
                status = "Pendente"

        out_rows.append({
            "Descrição": desc_rec,
            "Categoria": cat_rec,
            "Pessoa Esperada": pessoa_rec,
            "Valor Esperado": round(valor_esp, 2),
            "Cadastrado": valor_cad,
            "Meses Média": int(_n),
            "Dia Cobrança": dia_cobranca,
            "Status": status,
            "Data Pagamento": data_pagamento or "",
            "Pessoa Pagou": pessoa_pagou,
            "Valor Pago": valor_pago,
            "Diferença": round(valor_pago - valor_esp, 2) if match is not None else None,
        })

    return pd.DataFrame(out_rows)


# ============================================================================
# Auditoria Fatura × Lançamentos individuais
# ============================================================================

def auditar_fatura_vs_lancamentos(linhas_fatura: list, df_lanc: pd.DataFrame, cartao_substring: str, competencia: str, tol_valor: float = 0.01, tol_dias: int = 1) -> dict:
    """Compara linhas de uma fatura (já extraída) com lançamentos individuais.

    linhas_fatura: lista de dicts {data: 'DD/MM/YYYY', valor: float, descricao: str}
    Retorna: {bateu: [...], faltando_na_planilha: [...], extra_na_planilha: [...]}
    """
    if df_lanc.empty:
        return {"bateu": [], "faltando_na_planilha": linhas_fatura, "extra_na_planilha": []}

    # Filtra lançamentos do cartão + competência + Crédito
    df = df_lanc.copy()
    if "Cartão" in df.columns:
        df = df[df["Cartão"].astype(str).str.lower().str.contains(cartao_substring.lower(), na=False)]
    if "Competência" in df.columns:
        df = df[df["Competência"] == competencia]
    if "Forma Pgto" in df.columns:
        df = df[df["Forma Pgto"].astype(str).str.lower().str.contains("crédito|credito", na=False, regex=True)]

    lanc_pendentes = df.to_dict("records")
    bateu = []
    for lf in linhas_fatura:
        v_f = float(lf.get("valor", 0))
        d_f = _parse_data(lf.get("data", "")) if isinstance(lf.get("data"), str) else lf.get("data")
        match_idx = None
        for i, ln in enumerate(lanc_pendentes):
            if abs(float(ln.get("Valor", 0)) - v_f) > tol_valor:
                continue
            d_l = ln.get("Data_dt")
            if pd.notna(d_f) and pd.notna(d_l):
                if abs((d_l - d_f).days) > tol_dias:
                    continue
            match_idx = i
            break
        if match_idx is not None:
            bateu.append({"fatura": lf, "lancamento": lanc_pendentes.pop(match_idx)})

    faltando = [lf for lf in linhas_fatura if not any(b["fatura"] is lf for b in bateu)]
    return {
        "bateu": bateu,
        "faltando_na_planilha": faltando,
        "extra_na_planilha": lanc_pendentes,
    }


# ============================================================================
# Compromissos previstos pros próximos N meses
# ============================================================================

def compromissos_proximos_meses(df_lanc: pd.DataFrame, df_rec: pd.DataFrame, df_faturas: pd.DataFrame, n_meses: int = 6, partir_de: str = None) -> pd.DataFrame:
    """Retorna DataFrame com colunas: Mês, Parcelas, Contas Fixas, Faturas em Aberto, Total."""
    hoje = datetime.now()
    if partir_de:
        try:
            mes_atual, ano_atual = partir_de.split("/")
            mes_atual, ano_atual = int(mes_atual), int(ano_atual)
        except Exception:
            mes_atual, ano_atual = hoje.month, hoje.year
    else:
        mes_atual, ano_atual = hoje.month, hoje.year

    out = []
    m, y = mes_atual, ano_atual
    for _ in range(n_meses):
        comp = f"{m:02d}/{y}"

        # fixas respeitando vigência (coluna Fim) — muda mês a mês
        fixas_mes = 0.0
        rec_desp = _recorrentes_despesa(df_rec, comp)
        if not rec_desp.empty and "Valor" in rec_desp.columns:
            fixas_mes = float(rec_desp["Valor"].sum())

        parcelas = 0.0
        if not df_lanc.empty and "Mês Caixa" in df_lanc.columns:
            no_mes = df_lanc[
                (df_lanc["Mês Caixa"] == comp)
                & (df_lanc["Tipo"].astype(str).str.lower() == "despesa")
                & (df_lanc.get("Parcela", pd.Series([""] * len(df_lanc), index=df_lanc.index)).astype(str).str.strip() != "")
            ]
            parcelas = float(no_mes["Valor"].sum())

        faturas_abertas = 0.0
        if not df_faturas.empty and "Vencimento_dt" in df_faturas.columns:
            f_mes = df_faturas[
                (df_faturas["Vencimento_dt"].dt.month == m)
                & (df_faturas["Vencimento_dt"].dt.year == y)
                & (df_faturas["Status"].astype(str).str.lower() == "pendente")
            ]
            for _, fr in f_mes.iterrows():
                total_fat = float(fr.get("Total_num", 0) or 0)
                if total_fat <= 0 and not df_lanc.empty:
                    # mesma estimativa do card Faturas (Data Caixa ≈ vencimento) — estimar por
                    # competência pegava compras do mês errado do ciclo (fatura de agosto
                    # carrega compras de julho) e divergia do card
                    total_fat, _ = fatura_estimada(
                        str(fr.get("Cartão", "")).strip(),
                        str(fr.get("Mês Referência", "")).strip(),
                        df_lanc,
                        vencimento=str(fr.get("Vencimento", "")).strip(),
                    )
                faturas_abertas += total_fat

        out.append({
            "Mês": comp,
            "Parcelas em curso": parcelas,
            "Contas fixas": fixas_mes,
            "Faturas em aberto": faturas_abertas,
            "Total": parcelas + fixas_mes + faturas_abertas,
        })

        m += 1
        if m > 12:
            m = 1
            y += 1

    return pd.DataFrame(out)


# ============================================================================
# KPIs da família (Visão Geral)
# ============================================================================

def kpis_familia(df_lanc: pd.DataFrame, df_saldo: pd.DataFrame, competencia: str, modo: str = "Caixa") -> dict:
    """Retorna dict com KPIs principais separados por pessoa."""
    coluna_mes = "Mês Caixa" if modo == "Caixa" else "Competência"
    no_mes = df_lanc[df_lanc[coluna_mes] == competencia].copy() if not df_lanc.empty else df_lanc

    splits = split_movimentos(no_mes)
    receitas = splits["receitas"]
    despesas = splits["despesas"]
    aportes = splits["aportes"]

    def por_pessoa(df):
        if df.empty or "Pessoa" not in df.columns:
            return {}
        return df.groupby("Pessoa")["Valor"].sum().to_dict()

    rec_pessoa = por_pessoa(receitas)
    desp_pessoa = por_pessoa(despesas)
    aporte_pessoa = por_pessoa(aportes)
    saldo_estocado = saldo_estocado_atual(df_saldo)

    return {
        "competencia": competencia,
        "modo": modo,
        "receita_total": float(receitas["Valor"].sum()) if not receitas.empty else 0.0,
        "receita_por_pessoa": rec_pessoa,
        "despesa_total": float(despesas["Valor"].sum()) if not despesas.empty else 0.0,
        "despesa_por_pessoa": desp_pessoa,
        "aporte_total": float(aportes["Valor"].sum()) if not aportes.empty else 0.0,
        "aporte_por_pessoa": aporte_pessoa,
        "saldo_estocado": saldo_estocado,
        "saldo_estocado_total": sum(saldo_estocado.values()),
        "saldo_mes": float(receitas["Valor"].sum() if not receitas.empty else 0) - float(despesas["Valor"].sum() if not despesas.empty else 0) - float(aportes["Valor"].sum() if not aportes.empty else 0),
    }


# ============================================================================
# Redesign v2 (16/06/2026): baldes, livre-pra-gastar, metas, rendimento
# ============================================================================

@st.cache_data(ttl=60)
def load_metas() -> pd.DataFrame:
    try:
        rows = _records_formatted("Metas")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    if "Alvo" in df.columns:
        df["Alvo_num"] = df["Alvo"].apply(_parse_valor)
    return df


def meta_valor(df_metas: pd.DataFrame, nome_contem: str) -> float:
    """Retorna o alvo numérico da primeira meta cujo nome contém `nome_contem` (case-insensitive)."""
    if df_metas.empty or "Meta" not in df_metas.columns:
        return 0.0
    mask = df_metas["Meta"].astype(str).str.lower().str.contains(nome_contem.lower(), na=False)
    sub = df_metas[mask]
    if sub.empty:
        return 0.0
    return float(sub.iloc[0].get("Alvo_num", 0) or 0)


def classificar_baldes(df_desp: pd.DataFrame, df_rec: pd.DataFrame) -> dict:
    """Classifica despesas em 3 baldes: Fixo / Recorrente-parcela / Flexível.

    - Recorrente/parcela: lançamento com Parcela preenchida (compra parcelada no cartão)
    - Fixo: bate com uma recorrente ativa cadastrada (conta fixa mensal)
    - Flexível: o resto (gasto variável à vista — o que dá pra cortar)

    Retorna {'Fixo': {total, itens[]}, 'Recorrente': {...}, 'Flexível': {...}}.
    """
    vazio = {b: {"total": 0.0, "itens": []} for b in ("Fixo", "Recorrente", "Flexível")}
    if df_desp.empty:
        return vazio

    df = classificar_fixa_variavel(df_desp, df_rec)  # adiciona 'Tipo Despesa' = Fixa/Variável

    def balde_de(row):
        parc = str(row.get("Parcela", "")).strip()
        if parc:
            return "Recorrente"
        return "Fixo" if str(row.get("Tipo Despesa", "")) == "Fixa" else "Flexível"

    df = df.copy()
    df["_Balde"] = df.apply(balde_de, axis=1)

    out = {}
    for balde in ("Fixo", "Recorrente", "Flexível"):
        sub = df[df["_Balde"] == balde]
        total = float(sub["Valor"].sum()) if not sub.empty else 0.0
        # detalhe agrupado por Descrição (top 6) + "outros"
        if not sub.empty:
            g = sub.groupby("Descrição")["Valor"].sum().sort_values(ascending=False)
            itens = [{"desc": d, "valor": float(v)} for d, v in g.head(6).items()]
            if len(g) > 6:
                itens.append({"desc": f"+ {len(g) - 6} itens", "valor": float(g.iloc[6:].sum())})
        else:
            itens = []
        out[balde] = {"total": total, "itens": itens}
    return out


def livre_para_gastar(df_lanc: pd.DataFrame, df_rec: pd.DataFrame, df_faturas: pd.DataFrame, df_saldo: pd.DataFrame, competencia: str) -> dict:
    """Quanto ainda dá pra gastar este mês com tranquilidade.

    livre = receita − contas fixas − faturas a pagar − gastos flexíveis já feitos
    (estilo Finanzguru/Rocket 'safe to spend'). Retorna o número + a conta de chegada.
    """
    k = kpis_familia(df_lanc, df_saldo, competencia, modo="Competência")
    receita = k["receita_total"]

    rec_desp = _recorrentes_despesa(df_rec, competencia)
    fixas = float(rec_desp["Valor"].sum()) if not rec_desp.empty and "Valor" in rec_desp.columns else 0.0

    # faturas pendentes (a debitar) na janela do mês
    faturas_pagar = 0.0
    if not df_faturas.empty and "Vencimento_dt" in df_faturas.columns:
        hoje = pd.Timestamp(datetime.now().date())
        pend = df_faturas[df_faturas["Status"].astype(str).str.lower() == "pendente"].copy()
        pend["_dias"] = (pend["Vencimento_dt"] - hoje).dt.days
        pend = pend[(pend["_dias"] >= -5) & (pend["_dias"] <= 35)]
        for _, fr in pend.iterrows():
            v = float(fr.get("Total_num", 0) or 0)
            if v <= 0:
                v, _q = fatura_estimada(str(fr.get("Cartão", "")), str(fr.get("Mês Referência", "")), df_lanc)
            faturas_pagar += v

    # gastos flexíveis já feitos (competência) que NÃO são fixos nem parcela
    no_mes = df_lanc[df_lanc["Competência"] == competencia] if "Competência" in df_lanc.columns else df_lanc
    splits = split_movimentos(no_mes)
    bald = classificar_baldes(splits["despesas"], df_rec)
    flex_gasto = bald["Flexível"]["total"]

    livre = receita - fixas - faturas_pagar - flex_gasto
    return {
        "livre": livre,
        "receita": receita,
        "fixas": fixas,
        "faturas_pagar": faturas_pagar,
        "flex_gasto": flex_gasto,
    }


def rendimento_investido(df_saldo: pd.DataFrame) -> dict:
    """Rendimento por MODALIDADE (último − primeiro snapshot de cada uma), descontando aportes.
    Modalidade com 1 snapshot só ainda não rende (fica de fora da conta) — evita que um
    banco novo em data diferente distorça o total. Retorna {pct, valor} ou {}."""
    if df_saldo.empty or "Data Snapshot_dt" not in df_saldo.columns or "Saldo Total" not in df_saldo.columns:
        return {}
    if "Modalidade" not in df_saldo.columns:
        return {}
    base = ganho = 0.0
    # conta = Pessoa + banco (21/09: Inter do Wesley e Inter da Sabrina caíam no mesmo grupo
    # e o "rendimento" virava a diferença entre saldos de pessoas diferentes)
    d = df_saldo.dropna(subset=["Data Snapshot_dt"]).copy()
    d["_conta"] = _chave_conta(d)
    for _, g in d.groupby("_conta"):
        g = g.sort_values("Data Snapshot_dt")
        if len(g) < 2:
            continue
        ini = float(g.iloc[0]["Saldo Total"]); fim = float(g.iloc[-1]["Saldo Total"])
        apo = float(g["Aportado no Mês"].sum()) if "Aportado no Mês" in g.columns else 0.0
        base += ini
        ganho += fim - ini - apo
    if base <= 0:
        return {}
    return {"pct": ganho / base * 100, "valor": ganho}


def serie_estocado(df_saldo: pd.DataFrame) -> pd.DataFrame:
    """Série temporal do total investido: em cada data com snapshot, soma o último valor
    CONHECIDO de cada modalidade (forward-fill) — bancos chegam em datas diferentes."""
    if df_saldo.empty or "Data Snapshot_dt" not in df_saldo.columns or "Saldo Total" not in df_saldo.columns:
        return pd.DataFrame()
    d = df_saldo.dropna(subset=["Data Snapshot_dt"]).copy()
    if d.empty:
        return pd.DataFrame()
    piv = pivot_contas(d)
    if piv.empty:
        return pd.DataFrame()
    out = piv.sum(axis=1).reset_index()
    out.columns = ["Data Snapshot_dt", "Saldo Total"]
    return out


_RE_TICKER = r"\b([A-Z]{4}\d{1,2})\b"


def _ticker(d: pd.DataFrame) -> pd.Series:
    """Ticker (ITSA4, COGN3, BHIA3…) extraído do Produto; vazio pra renda fixa / total agregado."""
    if "Produto" not in d.columns:
        return pd.Series("", index=d.index)
    return d["Produto"].astype(str).str.extract(_RE_TICKER)[0].fillna("")


def _chave_conta(d: pd.DataFrame) -> pd.Series:
    """Conta investível = Pessoa + banco [+ papel]. Mesma instituição pra Wesley e Sabrina são contas
    DIFERENTES (bug 21/09: pivot só por Modalidade fazia o Inter da Sabrina sumir atrás do
    Inter do Wesley e a curva não batia com a planilha). 13/10: no mesmo banco, renda variável
    é 1 linha por papel (ITSA4, COGN3…) — o ticker no Produto vira parte da chave; sem ticker
    (CDB, Cofrinhos, total agregado) a chave continua Pessoa · banco, então o histórico antigo
    com Produto vazio e o novo com 'Cofrinhos' seguem a mesma conta."""
    pessoa = d["Pessoa"].astype(str).str.strip() if "Pessoa" in d.columns else pd.Series("", index=d.index)
    mod = d["Modalidade"].astype(str).str.strip() if "Modalidade" in d.columns else pd.Series("—", index=d.index)
    tk = _ticker(d)
    base = (pessoa + " · " + mod).str.strip(" ·")
    return base.where(tk == "", base + " · " + tk)


def pivot_contas(df_saldo: pd.DataFrame) -> pd.DataFrame:
    """Datas × contas (Pessoa · banco) com o último saldo conhecido de cada conta em cada
    data (forward-fill) — bancos chegam em datas diferentes, print por print."""
    if df_saldo.empty or "Data Snapshot_dt" not in df_saldo.columns or "Saldo Total" not in df_saldo.columns:
        return pd.DataFrame()
    d = df_saldo.dropna(subset=["Data Snapshot_dt"]).copy()
    if d.empty:
        return pd.DataFrame()
    d["_conta"] = _chave_conta(d)
    d = d.sort_values("Data Snapshot_dt")
    return d.pivot_table(index="Data Snapshot_dt", columns="_conta",
                         values="Saldo Total", aggfunc="last").sort_index().ffill()


def historico_mensal_contas(df_saldo: pd.DataFrame) -> pd.DataFrame:
    """Mês × conta (Pessoa · banco) = último print de cada conta no mês (sem forward-fill:
    mês sem print da conta fica vazio). Espelha a aba 'Histórico Mensal' da planilha."""
    if df_saldo.empty or "Data Snapshot_dt" not in df_saldo.columns or "Saldo Total" not in df_saldo.columns:
        return pd.DataFrame()
    d = df_saldo.dropna(subset=["Data Snapshot_dt"]).copy()
    if d.empty:
        return pd.DataFrame()
    d["_conta"] = _chave_conta(d)
    d["_mes"] = d["Data Snapshot_dt"].dt.to_period("M").astype(str)
    d = d.sort_values("Data Snapshot_dt")
    piv = d.pivot_table(index="_mes", columns="_conta", values="Saldo Total", aggfunc="last").sort_index()
    piv["Total"] = piv.sum(axis=1)
    return piv


@st.cache_data(ttl=60)
def load_custos() -> pd.DataFrame:
    """Custos das ferramentas do sistema (aba Custos Ferramenta)."""
    try:
        rows = _records_formatted("Custos Ferramenta")
    except Exception:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    if "Custo Mensal" in df.columns:
        df["Custo_num"] = df["Custo Mensal"].apply(_parse_valor)
    return df
