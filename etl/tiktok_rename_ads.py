"""
TikTok · Renombrar anuncios (Marketing API v1.3) — con verificación blindada.

Dos modos (variable de entorno MODE):
  - MODE=list   (por defecto)  -> SOLO lee. Baja el inventario de anuncios
                                  (ad_id, nombre actual, estado, adgroup, campaña)
                                  a tiktok_ads_inventory.json / .csv. No escribe nada.
  - MODE=rename                -> Renombra según etl/tiktok_rename_map.json.
                                  DRY-RUN por defecto (solo muestra antes->después).
                                  Solo escribe de verdad si APPLY=1.

SEGURIDAD (clave): la doc de TikTok NO garantiza que un patch_update preserve
los demás campos del creativo. Por eso, en APPLY, para CADA anuncio:
  1) toma foto del anuncio ANTES (todos los campos del creativo),
  2) hace POST /ad/update/ con patch_update:true cambiando SOLO ad_name,
  3) toma foto DESPUÉS y compara los campos protegidos,
  4) si algo que no sea el nombre cambió, SE DETIENE EN SECO y reporta.
Así un error del API no puede dañar anuncios vivos sin que nos enteremos.

Auth: header "Access-Token: <token>". Credenciales por entorno
(TIKTOK_ACCESS_TOKEN, TIKTOK_ADVERTISER_ID), igual que el ETL y el POC.

Mapa de renombrado: etl/tiktok_rename_map.json
  [
    {"ad_id": "123...", "new_name": "Nombre nuevo", "current_name": "(opcional, para validar)"},
    ...
  ]
"""

import os
import csv
import json
import sys
import time
import urllib.request
import urllib.parse
import urllib.error

BASE = "https://business-api.tiktok.com/open_api/v1.3"

# Campos que pedimos a /ad/get/. Incluye TODO el creativo para poder comparar
# antes/después y detectar cualquier cambio colateral.
AD_FIELDS = [
    "ad_id", "ad_name",
    "adgroup_id", "adgroup_name",
    "campaign_id", "campaign_name",
    "ad_format", "ad_text",
    "call_to_action", "call_to_action_id",
    "image_ids", "video_id",
    "landing_page_url",
    "identity_id", "identity_type",
    "operation_status", "secondary_status",
    "create_time", "modify_time",
]

# Campos del CREATIVO que NUNCA deben cambiar al renombrar. Si alguno cambia
# tras el patch, abortamos. Excluimos ad_name y modify_time (cambian legítimamente)
# y TAMBIÉN operation_status / secondary_status: al editar un anuncio, TikTok lo
# manda a reauditoría (AD_STATUS_REAUDIT) y luego retoma la entrega — eso es
# normal y NO es daño al creativo, así que no debe abortar.
PROTECTED = [
    "adgroup_id", "campaign_id",
    "ad_format", "ad_text",
    "call_to_action", "call_to_action_id",
    "image_ids", "video_id",
    "landing_page_url",
    "identity_id", "identity_type",
]

MAX_NAME_LEN = 512


def _env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and (not v or str(v).strip() == ""):
        print(f"[FATAL] Falta la variable de entorno {name}.")
        sys.exit(2)
    return v


def api_get(token, path, params):
    url = f"{BASE}{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Access-Token": token})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def api_post(token, path, body):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        headers={"Access-Token": token, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def fetch_ads(token, adv, ad_ids=None):
    """Baja anuncios de /ad/get/. Si ad_ids, filtra a esos; si no, todos."""
    out = []
    page = 1
    fields = json.dumps(AD_FIELDS)
    while True:
        params = {
            "advertiser_id": adv,
            "fields": fields,
            "page": page,
            "page_size": 100,
        }
        if ad_ids:
            params["filtering"] = json.dumps({"ad_ids": list(ad_ids)})
        r = api_get(token, "/ad/get/", params)
        if r.get("code") != 0:
            raise RuntimeError(
                f"/ad/get/ code={r.get('code')} msg={r.get('message')} req={r.get('request_id')}"
            )
        data = r["data"]
        out += data.get("list", [])
        pi = data.get("page_info", {})
        if page >= pi.get("total_page", 1):
            break
        page += 1
    return out


def write_inventory(ads, prefix):
    with open(f"{prefix}.json", "w", encoding="utf-8") as f:
        json.dump(ads, f, ensure_ascii=False, indent=2)
    cols = ["ad_id", "ad_name", "operation_status", "secondary_status",
            "adgroup_id", "adgroup_name", "campaign_id", "campaign_name"]
    with open(f"{prefix}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for a in ads:
            w.writerow([a.get(c, "") for c in cols])


def mode_list(token, adv):
    print("== MODO LISTA (solo lectura) ==")
    ads = fetch_ads(token, adv)
    print(f"Total anuncios: {len(ads)}")
    write_inventory(ads, "tiktok_ads_inventory")
    # Resumen legible en el log
    print(f"{'AD_ID':>20}  {'ESTADO':<22}  NOMBRE")
    for a in sorted(ads, key=lambda x: (x.get("campaign_name", ""), x.get("ad_name", ""))):
        print(f"{a.get('ad_id',''):>20}  {str(a.get('operation_status','')):<22}  {a.get('ad_name','')}")
    print("\nArtifacts: tiktok_ads_inventory.json / tiktok_ads_inventory.csv")


def load_rename_map():
    path = os.path.join(os.path.dirname(__file__), "tiktok_rename_map.json")
    if not os.path.exists(path):
        print(f"[FATAL] No existe {path}. Crea el mapa de renombrado primero.")
        sys.exit(2)
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    if not isinstance(m, list) or not m:
        print("[FATAL] tiktok_rename_map.json debe ser una lista no vacía.")
        sys.exit(2)
    return m


def diff_protected(before, after):
    """Devuelve lista de (campo, antes, después) para campos protegidos que cambiaron."""
    changed = []
    for k in PROTECTED:
        if before.get(k) != after.get(k):
            changed.append((k, before.get(k), after.get(k)))
    return changed


def mode_rename(token, adv, apply):
    print(f"== MODO RENOMBRAR ({'APLICAR' if apply else 'DRY-RUN'}) ==")
    rmap = load_rename_map()

    # Trae el estado actual de SOLO los anuncios del mapa
    ids = [str(e["ad_id"]).strip() for e in rmap if e.get("ad_id")]
    current = {a["ad_id"]: a for a in fetch_ads(token, adv, ad_ids=ids)}

    plan = []
    errors = []
    seen_targets = {}
    for e in rmap:
        ad_id = str(e.get("ad_id", "")).strip()
        new_name = str(e.get("new_name", "")).strip()
        rec = current.get(ad_id)
        if not rec:
            errors.append(f"ad_id {ad_id}: no existe en la cuenta (o sin acceso).")
            continue
        old_name = rec.get("ad_name", "")
        if not new_name:
            errors.append(f"ad_id {ad_id}: new_name vacío.")
            continue
        if len(new_name) > MAX_NAME_LEN:
            errors.append(f"ad_id {ad_id}: new_name supera {MAX_NAME_LEN} caracteres.")
            continue
        # Idempotencia: si el nombre real YA es el destino, está hecho -> no-op,
        # y NO validamos current_name (que apunta al nombre viejo pre-renombrado).
        if old_name == new_name:
            plan.append({"ad_id": ad_id, "adgroup_id": rec.get("adgroup_id"),
                         "old_name": old_name, "new_name": new_name, "noop": True})
            continue
        if e.get("current_name") and e["current_name"] != old_name:
            errors.append(
                f"ad_id {ad_id}: current_name del mapa ('{e['current_name']}') "
                f"NO coincide con el real ('{old_name}'). Revisa el mapa."
            )
            continue
        if new_name in seen_targets and seen_targets[new_name] != ad_id:
            errors.append(f"Nombre destino duplicado en el mapa: '{new_name}'.")
            continue
        seen_targets[new_name] = ad_id
        plan.append({"ad_id": ad_id, "adgroup_id": rec.get("adgroup_id"),
                     "old_name": old_name, "new_name": new_name,
                     "noop": old_name == new_name})

    print(f"\nEntradas en el mapa: {len(rmap)}  |  válidas: {len(plan)}  |  errores: {len(errors)}")
    for ep in errors:
        print("  [ERROR] " + ep)

    print("\nPlan de cambios (antes -> después):")
    for p in plan:
        tag = "  (sin cambio, se omite)" if p["noop"] else ""
        print(f"  {p['ad_id']}: '{p['old_name']}'  ->  '{p['new_name']}'{tag}")

    if errors:
        print("\n[STOP] Hay errores de validación. Corrige el mapa antes de aplicar. No se tocó nada.")
        sys.exit(1)

    todo = [p for p in plan if not p["noop"]]
    report = {"applied": [], "skipped_noop": [p["ad_id"] for p in plan if p["noop"]], "aborted": None}

    if not apply:
        print(f"\nDRY-RUN: {len(todo)} anuncios se renombrarían. No se escribió nada.")
        print("Para aplicar, corre el workflow con apply=true.")
        with open("tiktok_rename_report.json", "w", encoding="utf-8") as f:
            json.dump({"mode": "dry-run", "plan": plan}, f, ensure_ascii=False, indent=2)
        return

    # ---- APLICAR, con verificación blindada por cada anuncio ----
    print(f"\nAplicando {len(todo)} renombrados (con verificación antes/después)...")
    for i, p in enumerate(todo, 1):
        ad_id = p["ad_id"]
        before_list = fetch_ads(token, adv, ad_ids=[ad_id])
        if not before_list:
            report["aborted"] = {"ad_id": ad_id, "reason": "no se pudo leer ANTES"}
            print(f"[ABORT] {ad_id}: no se pudo leer el estado previo.")
            break
        before = before_list[0]

        body = {
            "advertiser_id": str(adv),
            "adgroup_id": str(p["adgroup_id"]),
            "patch_update": True,
            "creatives": [{"ad_id": ad_id, "ad_name": p["new_name"]}],
        }
        try:
            resp = api_post(token, "/ad/update/", body)
        except urllib.error.HTTPError as ex:
            payload = ex.read().decode("utf-8", "replace")
            report["aborted"] = {"ad_id": ad_id, "reason": f"HTTP {ex.code}: {payload[:400]}"}
            print(f"[ABORT] {ad_id}: HTTP {ex.code} -> {payload[:400]}")
            break

        if resp.get("code") != 0:
            msg = str(resp.get("message", ""))
            # Tipos de anuncio que este endpoint NO soporta (Smart+/Smart Creative):
            # no es un fallo nuestro ni un daño -> se SALTA y se continúa.
            if "not support" in msg.lower() or "smart" in msg.lower():
                report.setdefault("skipped_unsupported", []).append(
                    {"ad_id": ad_id, "reason": msg})
                print(f"  [SALTADO · no soportado] {ad_id}: {msg}")
                continue
            report["aborted"] = {"ad_id": ad_id,
                                 "reason": f"code={resp.get('code')} msg={msg}"}
            print(f"[ABORT] {ad_id}: API code={resp.get('code')} msg={msg}")
            break

        # Verificación: releer y comparar
        time.sleep(1.0)
        after_list = fetch_ads(token, adv, ad_ids=[ad_id])
        after = after_list[0] if after_list else {}
        collateral = diff_protected(before, after)
        if collateral:
            report["aborted"] = {"ad_id": ad_id, "reason": "CAMBIO COLATERAL detectado",
                                 "changed_fields": collateral}
            print(f"[ABORT · CRÍTICO] {ad_id}: el patch cambió campos que NO debía:")
            for (k, b, a) in collateral:
                print(f"    - {k}: '{b}'  ->  '{a}'")
            print("    Se detiene TODO. Revisa este anuncio en TikTok Ads Manager.")
            break

        if after.get("ad_name") != p["new_name"]:
            report["aborted"] = {"ad_id": ad_id,
                                 "reason": f"nombre no quedó aplicado (quedó '{after.get('ad_name')}')"}
            print(f"[ABORT] {ad_id}: el nombre no quedó como se pidió.")
            break

        report["applied"].append({"ad_id": ad_id, "old_name": p["old_name"],
                                   "new_name": p["new_name"]})
        print(f"  [OK {i}/{len(todo)}] {ad_id}: '{p['old_name']}' -> '{p['new_name']}'  (creativo intacto)")

    with open("tiktok_rename_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"\nResumen: renombrados OK={len(report['applied'])}, "
          f"omitidos(sin cambio)={len(report['skipped_noop'])}, "
          f"saltados(no soportados)={len(report.get('skipped_unsupported', []))}, "
          f"abortado={'sí' if report['aborted'] else 'no'}")
    if report["aborted"]:
        print("[RESULTADO] Se detuvo por un problema. Nada más se tocó. Revisa el reporte.")
        sys.exit(1)
    print("[RESULTADO] Todos los renombrados se aplicaron y se verificó que el creativo quedó intacto.")


def main():
    token = _env("TIKTOK_ACCESS_TOKEN", required=True)
    adv = _env("TIKTOK_ADVERTISER_ID", required=True)
    mode = (_env("MODE", "list") or "list").strip().lower()
    apply = (_env("APPLY", "0") or "0").strip() == "1"

    if mode == "list":
        mode_list(token, adv)
    elif mode == "rename":
        mode_rename(token, adv, apply)
    else:
        print(f"[FATAL] MODE desconocido: {mode}. Usa 'list' o 'rename'.")
        sys.exit(2)


if __name__ == "__main__":
    main()
