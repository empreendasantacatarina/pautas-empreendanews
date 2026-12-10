"""Publica no Instagram os stories da fila cuja matéria JÁ ESTÁ NO AR em empreendanews.com.br.

Roda no GitHub Actions (.github/workflows/stories.yml). Só usa a biblioteca padrão.

Regra do usuário (10/12/2026): nunca publicar story de matéria que ainda não saiu no site.
A prova de publicação é a página da matéria em empreendanews.com.br/noticia/<slug>, listada no
perfil público da redação, com data de publicação já passada e contendo o link da nossa página
(o crédito "Com informações de" aponta para .../m/<pagina>.html).

Arquivos:
  stories/fila.json    escrito pela rotina local (Claude): [{nome, pagina, titulo, jpg_url, criado_em}]
  stories/estado.json  escrito por este script: {"itens": {nome: {...}}, "site": {slug: pagina|null}}

Variáveis de ambiente:
  IG_TOKEN   token de longa duração do Instagram (secret). Sem ele, roda em modo simulação.
  IG_USUARIO nome de usuário esperado (padrão empreendanews_), para nunca publicar em outra conta.
  SIMULAR=1  força o modo simulação (não publica e não grava estado).
"""
import datetime as dt
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

RAIZ = pathlib.Path(__file__).resolve().parent.parent
FILA = RAIZ / "stories" / "fila.json"
ESTADO = RAIZ / "stories" / "estado.json"
PERFIL = "https://empreendanews.com.br/perfil-colunista/empreendanews"
SITE = "https://empreendanews.com.br"
GRAPH = "https://graph.instagram.com/v27.0"
BRT = dt.timezone(dt.timedelta(hours=-3))
HORA_INICIO, HORA_FIM = 7, 22      # só publica entre 7h e 21h59 (Brasília)
VALIDADE = dt.timedelta(hours=24)  # story parado há mais que isso é descartado
INTERVALO = dt.timedelta(minutes=40)  # espaço mínimo entre dois stories
UA = {"User-Agent": "Mozilla/5.0 (compatible; EmpreendaNewsStories/1.0)"}

TOKEN = os.environ.get("IG_TOKEN", "").strip()
SIMULAR = os.environ.get("SIMULAR") == "1" or not TOKEN
USUARIO = os.environ.get("IG_USUARIO", "empreendanews_")


def log(*a):
    print(*a, flush=True)


def baixar(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def graph(metodo, caminho, **params):
    params["access_token"] = TOKEN
    dados = urllib.parse.urlencode(params).encode()
    url = f"{GRAPH}/{caminho}"
    if metodo == "GET":
        req = urllib.request.Request(f"{url}?{dados.decode()}", headers=UA)
    else:
        req = urllib.request.Request(url, data=dados, headers=UA, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        corpo = e.read().decode("utf-8", "replace").replace(TOKEN, "***") if TOKEN else ""
        raise RuntimeError(f"Instagram {metodo} {caminho}: HTTP {e.code} {corpo[:500]}") from None


def ler_json(p, padrao):
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))  # aceita o BOM do PowerShell
    except FileNotFoundError:
        return padrao


def quando(s):
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=BRT)


def materias_no_ar(cache, agora):
    """Mapa pagina -> url da matéria no site, só para matérias já publicadas."""
    st, html = baixar(PERFIL)
    if st != 200:
        raise RuntimeError(f"perfil respondeu {st}")
    slugs = sorted(set(re.findall(r'href="/noticia/([a-z0-9-]+)"', html)))
    if not slugs:
        raise RuntimeError("perfil sem nenhuma matéria: página mudou ou está fora do ar")
    for velho in [s for s in cache if s not in slugs]:
        del cache[velho]  # o perfil mostra só as ~20 últimas; o resto sai do cache
    no_ar = {}
    for slug in slugs:
        # Matéria sem link nosso não muda depois de publicada: o cache evita baixar de novo.
        if slug in cache and cache[slug] is None:
            continue
        url = f"{SITE}/noticia/{slug}"
        try:
            st, pag = baixar(url)
        except Exception as e:  # uma matéria fora do ar não derruba a rodada
            log("  aviso: não abriu", url, e)
            continue
        if st != 200:
            continue
        m = re.search(r"pautas-empreendanews/m/(\d{4}-\d{2}-\d{2}-redacao-[0-9a-f]{8})\.html", pag)
        d = re.search(r'"datePublished":"([^"]+)"', pag)
        if not m:
            cache[slug] = None
            continue
        if d and quando(d.group(1)) > agora:
            continue  # agendada para o futuro: ainda não conta
        cache[slug] = m.group(1)
        no_ar[m.group(1)] = url
    return no_ar


def publicar(ig_id, jpg_url):
    c = graph("POST", f"{ig_id}/media", image_url=jpg_url, media_type="STORIES")
    cid = c["id"]
    for _ in range(12):  # até 2 minutos
        s = graph("GET", cid, fields="status_code").get("status_code")
        if s == "FINISHED":
            break
        if s in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"contêiner {cid} terminou com {s}")
        time.sleep(10)
    return graph("POST", f"{ig_id}/media_publish", creation_id=cid)["id"]


def main():
    agora = dt.datetime.now(BRT)
    log("Agora:", agora.isoformat(timespec="minutes"), "| modo:", "SIMULAÇÃO" if SIMULAR else "PUBLICAÇÃO")
    fila = ler_json(FILA, [])
    estado = ler_json(ESTADO, {"itens": {}, "site": {}})
    itens, cache = estado.setdefault("itens", {}), estado.setdefault("site", {})

    # A rotina local tira da fila os itens com mais de 2 dias; aqui some o estado deles também.
    # Seguro: sem item na fila, não há o que republicar.
    nomes = {f["nome"] for f in fila}
    for velho in [n for n, i in itens.items()
                  if n not in nomes and agora - quando(i["quando"]) > dt.timedelta(days=3)]:
        del itens[velho]

    pendentes = []
    for f in fila:
        if f["nome"] in itens:
            continue
        if agora - quando(f["criado_em"]) > VALIDADE:
            itens[f["nome"]] = {"estado": "descartado", "motivo": "matéria não saiu em 24h",
                                "quando": agora.isoformat(timespec="minutes")}
            log("Descartado (24h):", f["titulo"])
            continue
        pendentes.append(f)
    log(len(pendentes), "story(s) aguardando matéria")
    if SIMULAR and not pendentes:  # diagnóstico: confirma que o site responde daqui
        log("Teste do site:", len(materias_no_ar(dict(cache), agora)), "matéria(s) da redação no ar no perfil")

    if pendentes:
        no_ar = materias_no_ar(cache, agora)
        prontos = [f for f in pendentes if f["pagina"] in no_ar]
        for f in pendentes:
            log(" ", "NO AR    " if f in prontos else "aguardando", f["titulo"])

        ultimo = max((quando(i["quando"]) for i in itens.values() if i.get("estado") == "publicado"),
                     default=None)
        if not prontos:
            pass
        elif not (HORA_INICIO <= agora.hour < HORA_FIM):
            log("Fora do horário de publicação (7h às 22h): fica para a próxima rodada.")
        elif ultimo and agora - ultimo < INTERVALO:
            log("Último story foi às", ultimo.strftime("%H:%M"), "- espera o intervalo de 40 min.")
        else:
            f = min(prontos, key=lambda x: (x["criado_em"], x["nome"]))  # um por rodada, o mais antigo
            st, _ = baixar(f["jpg_url"])
            if st != 200:
                raise RuntimeError(f"JPG do story respondeu {st}: {f['jpg_url']}")
            if SIMULAR:
                log("SIMULAÇÃO: publicaria agora", f["titulo"], "->", no_ar[f["pagina"]])
            else:
                eu = graph("GET", "me", fields="user_id,username")
                if eu.get("username") != USUARIO:
                    raise RuntimeError(f"token é da conta {eu.get('username')!r}, não de {USUARIO!r}")
                # Marca antes de publicar: se algo falhar no meio, o story não sai duas vezes.
                itens[f["nome"]] = {"estado": "tentando", "quando": agora.isoformat(timespec="minutes"),
                                    "titulo": f["titulo"]}
                gravar(estado)
                mid = publicar(eu["user_id"], f["jpg_url"])
                itens[f["nome"]] = {"estado": "publicado", "media_id": mid,
                                    "quando": agora.isoformat(timespec="minutes"),
                                    "materia": no_ar[f["pagina"]], "titulo": f["titulo"]}
                log("PUBLICADO:", f["titulo"], "media", mid)

    if SIMULAR:
        log("Simulação: estado.json não foi gravado.")
        return
    gravar(estado)


def gravar(estado):
    if not SIMULAR:
        ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("ERRO:", e)
        sys.exit(1)
