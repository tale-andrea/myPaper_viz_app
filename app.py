"""Paper Extractor: da DOI / URL / arXiv -> titolo, autori, abstract, figure."""
import io, json, re, zipfile
from urllib.parse import urljoin

import requests
import streamlit as st
from bs4 import BeautifulSoup

UA = {"User-Agent": "Mozilla/5.0 (compatible; PaperExtractor/1.0; mailto:tuo@email.it)"}
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>?#]+", re.I)
ARXIV_URL_RE = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([^\s?#]+)", re.I)
ARXIV_ID_RE = re.compile(r"^(?:arxiv:)?\s*(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?$", re.I)


def norm_arxiv(x):
    x = re.sub(r"\.pdf$", "", x.strip("/"), flags=re.I)
    return re.sub(r"v\d+$", "", x)


def get(url, **kw):
    return requests.get(url, headers=UA, timeout=25, **kw)


def clean(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t or "")).strip()


def parse_input(s):
    s = s.strip()
    m = ARXIV_URL_RE.search(s)
    if m:
        return "arxiv", norm_arxiv(m.group(1))
    m = ARXIV_ID_RE.match(s)
    if m:
        return "arxiv", norm_arxiv(m.group(1))
    m = DOI_RE.search(s)
    if m:
        doi = m.group(0).rstrip(".,;)")
        if doi.lower().startswith("10.48550/arxiv."):
            return "arxiv", doi.split("arXiv.", 1)[-1].split("arxiv.", 1)[-1]
        return "doi", doi
    if s.startswith("http"):
        return "url", s
    return None, None


# ---------- metadati ----------
def crossref(doi):
    try:
        r = get(f"https://api.crossref.org/works/{doi}")
        if r.status_code != 200:
            return {}
        m = r.json()["message"]
        authors = [(" ".join(filter(None, [a.get("given"), a.get("family")])) or a.get("name", ""))
                   for a in m.get("author", [])]
        ab = re.sub(r"^\s*abstract\s*", "", clean(m.get("abstract")), flags=re.I)
        return dict(title=clean((m.get("title") or [""])[0]), authors=authors, abstract=ab,
                    journal=clean((m.get("container-title") or [""])[0]), url=m.get("URL", ""))
    except Exception:
        return {}


def europepmc(doi):
    try:
        r = get("https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params=dict(query=f'DOI:"{doi}"', format="json", resultType="core"))
        res = r.json().get("resultList", {}).get("result", [])
        if not res:
            return {}
        x = res[0]
        authors = [a.strip() for a in x.get("authorString", "").rstrip(".").split(",") if a.strip()]
        return dict(title=clean(x.get("title")), authors=authors, abstract=clean(x.get("abstractText")),
                    pmcid=x.get("pmcid", ""), journal=x.get("journalTitle", ""))
    except Exception:
        return {}


def html_meta(soup):
    def metas(*names):
        out = []
        for n in names:
            out += [t.get("content", "").strip() for t in soup.find_all("meta", attrs={"name": n})]
            out += [t.get("content", "").strip() for t in soup.find_all("meta", attrs={"property": n})]
        return [o for o in out if o]
    title = (metas("citation_title", "dc.title", "og:title") or [""])[0]
    authors = metas("citation_author", "dc.creator")
    ab = (metas("citation_abstract", "dc.description", "description", "og:description") or [""])[0]
    return dict(title=clean(title), authors=authors, abstract=clean(ab))


# ---------- figure ----------
def figs_from_html(soup, base):
    figs, seen = [], set()
    for f in soup.find_all("figure"):
        img = f.find("img")
        if not img:
            continue
        src = img.get("data-src") or img.get("data-lazy-src") or img.get("src")
        if not src and img.get("srcset"):
            src = img["srcset"].split(",")[-1].strip().split(" ")[0]
        if not src or src.startswith("data:"):
            continue
        url = urljoin(base, src)
        if url in seen or re.search(r"(icon|logo|sprite|avatar)", url, re.I):
            continue
        seen.add(url)
        cap = f.find("figcaption")
        figs.append(dict(url=url, caption=clean(cap.get_text(" ")) if cap else ""))
    return figs


def figs_from_europepmc(pmcid):
    try:
        r = get(f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML")
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.content, "xml")
        figs = []
        for f in soup.find_all("fig"):
            g = f.find("graphic")
            href = g.get("xlink:href") if g else None
            if not href:
                continue
            label = clean(f.find("label").get_text()) if f.find("label") else ""
            cap = clean(f.find("caption").get_text(" ")) if f.find("caption") else ""
            figs.append(dict(url=f"https://europepmc.org/articles/{pmcid}/bin/{href}.jpg",
                             caption=(label + " " + cap).strip()))
        return figs
    except Exception:
        return []


# ---------- pipeline ----------
def figs_from_pdf(pdf_url, min_side=150, max_figs=40):
    """Ultimo ripiego: estrae le immagini raster incorporate nel PDF."""
    try:
        import fitz  # PyMuPDF
        r = get(pdf_url)
        if r.status_code != 200:
            return []
        doc = fitz.open(stream=r.content, filetype="pdf")
        figs, seen = [], set()
        for pno, page in enumerate(doc, 1):
            for img in page.get_images(full=True):
                xref = img[0]
                if xref in seen:
                    continue
                seen.add(xref)
                pix = fitz.Pixmap(doc, xref)
                if pix.width < min_side or pix.height < min_side:
                    continue
                if pix.n - pix.alpha >= 4:  # CMYK -> RGB
                    pix = fitz.Pixmap(fitz.csRGB, pix)
                figs.append(dict(url=f"{pdf_url}#page={pno}", data=pix.tobytes("png"),
                                 caption=f"Immagine estratta dal PDF, pagina {pno}"))
                if len(figs) >= max_figs:
                    return figs
        return figs
    except Exception:
        return []


def extract_arxiv(aid):
    out = dict(title="", authors=[], abstract="", figures=[], source="arXiv", log=[])
    try:
        r = get("http://export.arxiv.org/api/query", params={"id_list": aid})
        e = BeautifulSoup(r.content, "xml").find("entry")
        if e:
            out["title"] = clean(e.find("title").get_text())
            out["abstract"] = clean(e.find("summary").get_text())
            out["authors"] = [clean(a.find("name").get_text()) for a in e.find_all("author")]
    except Exception:
        pass
    # 1) HTML nativo di arXiv, 2) ar5iv, 3) ar5iv.org
    for label, url in [("arXiv HTML", f"https://arxiv.org/html/{aid}"),
                       ("ar5iv", f"https://ar5iv.labs.arxiv.org/html/{aid}"),
                       ("ar5iv.org", f"https://ar5iv.org/html/{aid}")]:
        try:
            h = get(url, allow_redirects=True)
            out["log"].append(f"{label}: HTTP {h.status_code} ({h.url})")
            if h.status_code != 200:
                continue
            base = h.url if h.url.endswith("/") else h.url + "/"  # fix: path relativi (x1.png)
            figs = figs_from_html(BeautifulSoup(h.text, "html.parser"), base)
            out["log"].append(f"   -> {len(figs)} figure trovate nell'HTML")
            if figs:
                out["figures"], out["source"] = figs, f"arXiv API + {label}"
                return out
        except Exception as ex:
            out["log"].append(f"{label}: errore {type(ex).__name__}: {ex}")
            continue
    # 4) PDF
    figs = figs_from_pdf(f"https://arxiv.org/pdf/{aid}")
    out["log"].append(f"PDF: {len(figs)} immagini raster trovate")
    if figs:
        out["figures"], out["source"] = figs, "arXiv API + immagini dal PDF"
    return out


def extract_doi_or_url(kind, val):
    meta, figures, src = {}, [], []
    doi = val if kind == "doi" else None
    if doi:
        meta = crossref(doi)
        src.append("Crossref") if meta else None
        epmc = europepmc(doi)
        for k in ("title", "authors", "abstract"):
            if not meta.get(k) and epmc.get(k):
                meta[k] = epmc[k]
        if epmc.get("pmcid"):
            figures = figs_from_europepmc(epmc["pmcid"])
            src.append("Europe PMC") if figures else None
    page = f"https://doi.org/{doi}" if doi else val
    try:
        h = get(page, allow_redirects=True)
        if h.status_code == 200:
            soup = BeautifulSoup(h.text, "html.parser")
            hm = html_meta(soup)
            for k in ("title", "authors", "abstract"):
                if not meta.get(k) and hm.get(k):
                    meta[k] = hm[k]
            if not figures:
                figures = figs_from_html(soup, h.url)
                src.append("pagina web dell'editore") if figures else None
        else:
            src.append(f"(pagina editore non accessibile: HTTP {h.status_code})")
    except Exception as ex:
        src.append(f"(pagina editore non raggiungibile: {type(ex).__name__})")
    if not doi and not meta.get("title"):
        return meta | dict(figures=figures, source=", ".join(src), log=src)
    return dict(title=meta.get("title", ""), authors=meta.get("authors", []),
                abstract=meta.get("abstract", ""), figures=figures, source=", ".join(src), log=src)


def run(query):
    kind, val = parse_input(query)
    if kind == "arxiv":
        return extract_arxiv(val)
    if kind in ("doi", "url"):
        return extract_doi_or_url(kind, val)
    return None


@st.cache_data(show_spinner=False)
def download(url):
    try:
        r = get(url, headers={**UA, "Referer": url})
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
            return r.content
    except Exception:
        pass
    return None


# ---------- UI ----------
st.set_page_config(page_title="Paper Extractor", page_icon="📄", layout="wide")
st.title("📄 Paper Extractor")
st.caption("Inserisci un DOI o l'indirizzo web di un articolo: estraggo titolo, autori, abstract e figure.")

q = st.text_input("DOI o URL", placeholder="10.1038/s41586-020-2649-2   oppure   https://arxiv.org/abs/1706.03762")

if q:
    cache = st.session_state.setdefault("res", {})
    if q in cache:
        d = cache[q]
    else:
        with st.spinner("Estraggo i dati..."):
            d = run(q)
        if d and d["figures"]:
            cache[q] = d
    if not d:
        st.error("Non riconosco né un DOI né un URL.")
        st.stop()

    st.subheader(d["title"] or "⚠️ Titolo non trovato")
    st.markdown("**Autori:** " + (", ".join(d["authors"]) if d["authors"] else "_non trovati_"))
    st.markdown("**Abstract**")
    st.write(d["abstract"] or "_non trovato_")
    st.caption(f"Fonti usate: {d.get('source') or 'nessuna'}")
    with st.expander("🔍 Diagnostica", expanded=not d["figures"]):
        st.write(f"Input interpretato come: **{parse_input(q)[0]}** → `{parse_input(q)[1]}`")
        for line in d.get("log", []):
            st.text(line)

    figs = d["figures"][:60]
    st.markdown(f"### Figure ({len(figs)})")
    if not figs:
        st.warning("Nessuna figura trovata. Molti editori (Elsevier, Wiley, Springer a pagamento…) "
                   "bloccano lo scraping; funziona meglio con articoli open access, PMC e arXiv.")
    else:
        zbuf, cols = io.BytesIO(), st.columns(3)
        with zipfile.ZipFile(zbuf, "w") as z:
            for i, f in enumerate(figs, 1):
                data = f.get("data") or download(f["url"])
                with cols[(i - 1) % 3]:
                    if data:
                        st.image(data, use_container_width=True)
                        ext = f["url"].split("?")[0].rsplit(".", 1)[-1][:4] or "jpg"
                        z.writestr(f"figure_{i:02d}.{ext}", data)
                    else:
                        st.write(f"🔗 [{f['url']}]({f['url']})")
                    st.caption(f["caption"][:300] or f"Figura {i}")
        c1, c2 = st.columns(2)
        c1.download_button("⬇️ Scarica figure (ZIP)", zbuf.getvalue(), "figures.zip", "application/zip")
        c2.download_button("⬇️ Scarica metadati (JSON)",
                           json.dumps({k: d[k] for k in ("title", "authors", "abstract")}, ensure_ascii=False, indent=2),
                           "metadata.json", "application/json")
