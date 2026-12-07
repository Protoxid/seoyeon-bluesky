"""
agent/image_engine.py — Kie.ai Image Generator with Canonical Reference Conditioning.

Generates photorealistic, identity-locked images of Han Seo-yeon through Kie.ai:
  - Models: gpt-image-2-6/sunburst-image-to-image (I2I) and gpt-image-2-6/sunburst-text-to-image (T2I/POV)
  - References: Conditioned on personas/seoyeon/master/a/a1_front.png via Kie file host
  - Aspect: 3:4 portrait (or 1:1) at 1K resolution (clean sensor grain, fast, budget-efficient)
  - Supports DRY_RUN mode (simulates full pipeline without consuming Kie credits)
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple
from PIL import Image

from .config import PROJECT_ROOT, config
from .visual_identity import build_image_prompt

KIE_API_BASE = "https://api.kie.ai"
KIE_UPLOAD_BASE = "https://kieai.redpandaai.co"
MASTER_A1_PATH = PROJECT_ROOT / "personas" / "seoyeon" / "master" / "a" / "a1_front.png"
MASTER_C5_PATH = PROJECT_ROOT / "personas" / "seoyeon" / "master" / "c" / "c5_relax_front.png"

LOCATIONS_DIR = PROJECT_ROOT / "personas" / "seoyeon" / "locations"
KNOWN_LOCATIONS = ("bathroom", "bedroom", "cafe", "kitchen", "rooftop", "studio", "window")


def _location_files(name: str, root: Optional[pathlib.Path] = None) -> List[pathlib.Path]:
    base = (root or LOCATIONS_DIR) / name
    try:
        return sorted(p for p in base.glob(f"{name}_0*.png") if p.is_file())
    except OSError:
        return []


def available_locations(root: Optional[pathlib.Path] = None) -> List[str]:
    """Known place names that currently have at least one private reference image on disk."""
    return [n for n in KNOWN_LOCATIONS if _location_files(n, root)]


def normalize_location(value, root: Optional[pathlib.Path] = None) -> Optional[str]:
    """Return a valid, available location name or None (unknown / absent / non-string)."""
    if not isinstance(value, str):
        return None
    name = value.strip().lower()
    return name if name in KNOWN_LOCATIONS and _location_files(name, root) else None


def location_reference_path(name, root: Optional[pathlib.Path] = None, rng=None) -> Optional[pathlib.Path]:
    """Pick one reference image of the place; None when the place or its files are missing."""
    norm = normalize_location(name, root)
    if not norm:
        return None
    import random
    return (rng or random).choice(_location_files(norm, root))


def _is_url_alive(url: str) -> bool:
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "SeoYeonAgent/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status in (200, 206)
    except Exception:
        return False


def get_or_upload_master_reference(path: pathlib.Path, api_key: str) -> Optional[str]:
    """
    Uploads the master identity face reference to Kie file host with disk caching.
    Reuses existing cached URL in .url sidecar if still alive.
    """
    if not path.exists():
        return None

    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    sidecar = path.with_suffix(path.suffix + ".url")

    if sidecar.exists():
        try:
            parts = sidecar.read_text(encoding="utf-8").strip().split()
            if len(parts) == 2 and parts[0] == digest and parts[1].startswith("http"):
                if _is_url_alive(parts[1]):
                    return parts[1]
        except Exception:
            pass

    # Upload base64 to Kie (downscale/compress oversized >3.5MB PNGs to avoid HTTP 413 / timeouts)
    raw_bytes = path.read_bytes()
    ext = path.suffix.lower().lstrip(".") or "png"
    mime = "jpeg" if ext == "jpg" else ext
    if len(raw_bytes) > 3_500_000:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                im = im.convert("RGB")
                im.thumbnail((1536, 1536))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=92, optimize=True)
                raw_bytes = buf.getvalue()
                ext, mime = "jpg", "jpeg"
        except Exception:
            pass
    b64_content = base64.b64encode(raw_bytes).decode("utf-8")
    payload = {
        "base64Data": f"data:image/{mime};base64,{b64_content}",
        "uploadPath": "images/persona",
        "fileName": f"{path.stem}_{digest[:10]}.{ext}",
    }

    url = f"{KIE_UPLOAD_BASE}/api/file-base64-upload"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            data_obj = data.get("data") if isinstance(data.get("data"), dict) else {}
            remote_url = data_obj.get("downloadUrl") or data_obj.get("url") or data.get("url")
            if remote_url:
                sidecar.write_text(f"{digest} {remote_url}\n", encoding="utf-8")
                return remote_url
    except Exception as e:
        print(f"[ImageEngine] Warning: Kie reference upload failed: {e}")

    return None


class ImageEngine:
    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or config.kie_api_key

    def generate_image(
        self,
        scene_description: str,
        mood: Optional[str] = None,
        aspect: str = "3:4",
        is_selfie: Optional[bool] = None,
        dry_run: Optional[bool] = None,
        location: Optional[str] = None,
        place: Optional[str] = None,
    ) -> Tuple[Optional[bytes], str, Optional[str]]:
        """
        Generates an authentic image through Kie.ai API.
        If is_selfie=True: Conditioned on master face reference (personas/seoyeon/master/a/a1_front.png).
        If is_selfie=False: Generates first-person POV environmental scene without subject face.
        If is_selfie=None: Automatically inferred from scene_description (POV vs selfie).
        Returns: (image_bytes, prompt_used, error_or_notes)
        """
        from .runtime import MODE
        is_dry = (dry_run if dry_run is not None else config.dry_run) or MODE.get() == "offline"
        self.last_task_id = ""
        self.last_outcome = "not_sent"
        self.last_location = None
        if not scene_description.strip():
            return None, "", "No grounded scene supplied"

        if is_selfie is None:
            desc_lower = scene_description.lower()
            has_explicit_pov = any(p in desc_lower for p in (
                "no people", "point-of-view", "pov", "looking down at", 
                "out the window", "stray cat", "cat on", "close-up of cup", 
                "close-up of book", "ceramic mug on", "steaming bowl", "pastry on"
            ))
            has_selfie_clues = any(s in desc_lower for s in (
                "selfie", "wearing", "her hair", "her face", "herself", 
                "portrait", "looking into camera", "in bed", "half-asleep", "holding phone"
            ))
            is_selfie = not (has_explicit_pov and not has_selfie_clues)

        loc_path = location_reference_path(location) if location else None
        self.last_location = loc_path.parent.name if loc_path else None
        prompt = build_image_prompt(scene_description, mood=mood, is_selfie=is_selfie, location_ref=bool(loc_path), place=place)

        if is_dry:
            dry_model = config.kie_image_model if (is_selfie or loc_path) else config.kie_pov_model
            print(f"[DRY-RUN Kie ImageEngine] Model: {dry_model}")
            if is_selfie:
                print(f"[DRY-RUN Kie ImageEngine] Master Ref: {MASTER_A1_PATH.name}")
            else:
                print(f"[DRY-RUN Kie ImageEngine] POV Environmental Shot (No Person/Face)")
            if loc_path:
                print(f"[DRY-RUN Kie ImageEngine] Location Ref: {loc_path.name}")
            print("[ImageEngine] Private generation prompt redacted.")
            buf = io.BytesIO()
            dummy_img = Image.new("RGB", (400, 533), color=(215, 210, 205))
            dummy_img.save(buf, format="JPEG")
            return buf.getvalue(), prompt, None

        if not self.api_key:
            return None, prompt, "KIE_API_KEY is not configured (check kie_key.txt or .env)."

        # 1. Obtain master face reference URLs (a1 + c5) for selfies
        ref_urls: List[str] = []
        if is_selfie:
            for ref_path in (MASTER_A1_PATH, MASTER_C5_PATH):
                u = get_or_upload_master_reference(ref_path, self.api_key)
                if u:
                    ref_urls.append(u)
        if is_selfie and len(ref_urls) < 2:
            return None, prompt, "Required identity references unavailable; selfie blocked"
        loc_url = get_or_upload_master_reference(loc_path, self.api_key) if loc_path else None
        if loc_path and not loc_url:
            # Location continuity is best-effort: regenerate the prompt without the place reference.
            print("[ImageEngine] Location reference unavailable; continuing without it.")
            loc_path = None
            self.last_location = None
            prompt = build_image_prompt(scene_description, mood=mood, is_selfie=is_selfie, place=place)
        if loc_url:
            ref_urls.append(loc_url)
        use_i2i = bool(ref_urls)
        model = config.kie_image_model if (is_selfie or use_i2i) else config.kie_pov_model

        # 2. Build task payload
        task_input: dict = {
            "prompt": prompt,
            "aspect_ratio": aspect,
            "resolution": config.kie_resolution,
            "background": "opaque",
        }
        if config.kie_quality:
            task_input["quality"] = config.kie_quality
        if use_i2i and "image-to-image" in model:
            task_input["input_urls"] = ref_urls
            print(f"[Kie ImageEngine] Model: {model} | References Fed: {len(ref_urls)} URLs (location ref: {'yes' if loc_url else 'no'})")
        else:
            print(f"[Kie ImageEngine] Model: {model} | Notice: Running {'text-to-image POV' if not is_selfie else 'text-to-image'}")

        print("[ImageEngine] Generation prompt redacted.")

        payload = {
            "model": model,
            "input": task_input,
        }

        # 3. Create task on Kie
        create_url = f"{KIE_API_BASE}/api/v1/jobs/createTask"
        req = urllib.request.Request(
            create_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )

        self.last_outcome = "uncertain"
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("code") not in (None, 200):
                    self.last_outcome = "rejected"
                task_id = (data.get("data") or {}).get("taskId")
                if not task_id:
                    return None, prompt, f"Kie did not return taskId: {json.dumps(data)}"
        except Exception as e:
            return None, prompt, f"Kie createTask failed: {e}"

        self.last_task_id = task_id
        from .budget_manager import budget_manager
        reservation = getattr(self, "reservation_id", None)
        if reservation:
            budget_manager.mark_submitted(reservation, task_id)
        # 4. Poll task completion
        print(f"[Kie ImageEngine] Task {task_id} queued on Kie ({model}). Polling...")
        poll_url = f"{KIE_API_BASE}/api/v1/jobs/recordInfo?taskId={task_id}"
        poll_headers = {"Authorization": f"Bearer {self.api_key}"}

        start_time = time.time()
        timeout = 360.0  # 6 minutes for busy GPU queues

        while time.time() - start_time < timeout:
            time.sleep(4.0)
            try:
                poll_req = urllib.request.Request(poll_url, headers=poll_headers)
                with urllib.request.urlopen(poll_req, timeout=20) as p_resp:
                    p_data = json.loads(p_resp.read().decode("utf-8"))
                    job_data = p_data.get("data") or {}
                    state = str(job_data.get("state", job_data.get("status", ""))).lower()

                    if state in ("success", "succeeded", "completed", "1"):
                        self.last_outcome = "completed"
                        if reservation:
                            from .budget_manager import IMAGE_GEN_COST
                            budget_manager.reconcile(reservation, IMAGE_GEN_COST, action_type="image_generation", details="provider completion; estimated tariff")
                        raw = job_data.get("resultJson") or job_data.get("result") or "{}"
                        res = json.loads(raw) if isinstance(raw, str) else raw
                        urls = (
                            res.get("resultUrls")
                            or res.get("urls")
                            or res.get("images")
                            or res.get("resultUrl")
                            or []
                        )
                        if isinstance(urls, str):
                            urls = [urls]
                        if not urls:
                            return None, prompt, "Kie reported success but returned no resultUrls."

                        img_url = urls[0]
                        print("[ImageEngine] Generated image retrieved; URL redacted.")

                        # 5. Download image binary
                        dl_req = urllib.request.Request(img_url, headers={"User-Agent": "SeoYeonAgent/1.0"})
                        with urllib.request.urlopen(dl_req, timeout=30) as dl_resp:
                            return dl_resp.read(), prompt, None

                    elif state in ("fail", "failed", "error", "2", "3"):
                        self.last_outcome = "rejected"
                        fail_msg = (
                            job_data.get("failMsg")
                            or job_data.get("errorMessage")
                            or "generation failed"
                        )
                        return None, prompt, f"Kie generation failed: {fail_msg}"

            except Exception as e:
                print(f"[Kie ImageEngine] Polling notice: {e}")

        return None, prompt, f"Kie task {task_id} timed out after {timeout}s"

    def query_task_receipt(self, task_id: str) -> Tuple[str, str]:
        """Read-only Kie.ai task receipt check. Returns (outcome, note)."""
        from .runtime import MODE
        if MODE.get() == "offline" or not self.api_key or not task_id:
            return "unknown", "unavailable"

        poll_url = f"{KIE_API_BASE}/api/v1/jobs/recordInfo?taskId={urllib.parse.quote(task_id, safe='')}"
        req = urllib.request.Request(poll_url, headers={"Authorization": f"Bearer {self.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return "unknown", type(exc).__name__

        if data.get("code") not in (None, 200) or not isinstance(data.get("data"), dict):
            return "unknown", f"code={data.get('code')}"

        job_data = data.get("data") or {}
        raw_state = job_data.get("state") if job_data.get("state") is not None else job_data.get("status", "")
        state = str(raw_state or "").strip().lower()
        success_flag = job_data.get("successFlag")

        if state in ("success", "succeeded", "completed", "1") or success_flag == 1:
            return "completed", f"state={state or success_flag}"
        if state in ("fail", "failed", "error", "2", "3") or success_flag in (2, 3):
            fail_msg = str(job_data.get("failMsg") or job_data.get("errorMessage") or state or "failed")[:120]
            return "failed", fail_msg
        return "pending", f"state={state or 'unknown'}"

    def reconcile_pending_image_reservations(
        self,
        budget_mgr=None,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, int]:
        """Settle submitted Kie.ai image reservations only against verified provider receipts."""
        counts = {"completed": 0, "failed": 0, "pending": 0, "missing_task_id": 0, "unknown": 0}
        from .runtime import MODE
        is_dry = (dry_run if dry_run is not None else config.dry_run) or MODE.get() != "live"
        if is_dry or not self.api_key:
            return counts

        if budget_mgr is None:
            from .budget_manager import budget_manager as mgr
        else:
            mgr = budget_mgr
        from .budget_manager import IMAGE_GEN_COST

        active = dict(mgr.get_active_reservations())
        for res_id, info in active.items():
            if not isinstance(info, dict):
                continue
            if info.get("status") != "submitted" or info.get("action_type") != "image_generation":
                continue
            if (info.get("provider") or "").lower() not in ("kie.ai", "kie", ""):
                continue

            task_id = str(info.get("request_id") or "").strip()
            if not task_id:
                counts["missing_task_id"] += 1
                continue

            outcome, note = self.query_task_receipt(task_id)
            if outcome == "completed":
                raw_amount = info.get("amount_usd")
                cost = float(raw_amount) if isinstance(raw_amount, (int, float)) and raw_amount > 0 else IMAGE_GEN_COST
                mgr.reconcile(
                    res_id,
                    cost,
                    model=info.get("model", ""),
                    action_type="image_generation",
                    details=f"kie receipt verified ({note})",
                    request_id=task_id,
                )
                counts["completed"] += 1
                print(f"[ImageEngine] Reconciled completed Kie task {task_id} ({res_id}, ${cost:.3f}).")
            elif outcome == "failed":
                mgr.reconcile(
                    res_id,
                    0.0,
                    model=info.get("model", ""),
                    action_type="image_generation",
                    details=f"kie receipt failed ({note})",
                    request_id=task_id,
                )
                counts["failed"] += 1
                print(f"[ImageEngine] Reconciled failed Kie task {task_id} ({res_id}, $0.000).")
            elif outcome == "pending":
                counts["pending"] += 1
            else:
                counts["unknown"] += 1

        if counts["missing_task_id"]:
            print(
                f"[ImageEngine] {counts['missing_task_id']} submitted Kie reservation(s) have no taskId; "
                "inspect with scripts/maintain.py pending."
            )
        return counts


image_engine = ImageEngine()
