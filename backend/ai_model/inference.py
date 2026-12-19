"""HanziPath inference matching the exploratory GZSL candidate protocol.
Legacy training dictionary and architecture remain unchanged.
"""
import csv
import hashlib
import sys
import threading
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image, ImageDraw, ImageFont
from torchvision import transforms
from rapidfuzz import process
from rapidfuzz.distance import Levenshtein

AI_MODEL_DIR = Path(__file__).resolve().parent
CHECKPOINT_PATH = AI_MODEL_DIR / "weights" / "best_model.pth"
CANDIDATE_PATH = AI_MODEL_DIR / "data" / "candidate_dictionary_gzsl.csv"
AUDIT_PATH = AI_MODEL_DIR / "data" / "template_audit_gzsl.csv"
TENSOR_PATH = AI_MODEL_DIR / "data" / "gzsl_template_inputs.npy"
CKPT_SHA = "be9b3dd7d1805a3e53be95acd5c86c59bb908d67737a847423dba800b9d4c26f"
CANDIDATE_SHA = "a0019c942d03ab3010ff55256a2f0551215e6320c2f7a933f4a318e10c3ec554"
AUDIT_SHA = "2d87252ee8863fe41b7de2ae8bb9668dec7192bc7b4d66884e6f0d4fa52ac410"
VOCAB = "<12345$"
sys.path.insert(0, str(AI_MODEL_DIR))


def check(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1048576), b""):
            h.update(block)
    return h.hexdigest()


def load_candidates(path=CANDIDATE_PATH):
    check(sha(path) == CANDIDATE_SHA, "GZSL candidate dictionary hash mismatch")
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    by_char = {r["character"]: r for r in rows}
    check(len(rows) == len(by_char) == 3864, "Candidate count mismatch")
    check(Counter(r["split"] for r in rows) == {"seen":3740,"unseen":124}, "Candidate split mismatch")
    groups = defaultdict(list)
    for c in sorted(by_char):
        s = by_char[c]["stroke"]
        check(len(c) == 1 and s and not set(s)-set("12345"), "Invalid stroke")
        groups[s].append(c)
    keys = sorted(groups, key=lambda s: groups[s][0])
    check(len(groups) == 3708, "Stroke group mismatch")
    return by_char, groups, keys


def nearest_stroke(raw, groups, keys):
    if raw in groups:
        return raw, 0, 1
    best, dist, _ = process.extract(raw, keys, scorer=Levenshtein.distance, limit=1)[0]
    tied = process.extract(raw, keys, scorer=Levenshtein.distance, score_cutoff=dist, limit=None)
    return best, int(dist), len(tied)


class HandwritingRecognizer:
    def __init__(self):
        from model.transformer import Transformer
        from ai_model.config import config
        import util
        check(config['mode'] == 'stroke' and config['image_size'] == 32, "Model configuration mismatch")
        check(util.get_alphabet('stroke') == VOCAB, "Stroke alphabet mismatch")
        check(sha(CHECKPOINT_PATH) == CKPT_SHA, "Checkpoint hash mismatch")
        self.device = torch.device("cpu")
        self.by_char, self.groups, self.keys = load_candidates()
        self.model = Transformer("stroke").to(self.device)
        state = torch.load(CHECKPOINT_PATH, map_location=self.device, weights_only=True)
        if 'state_dict' in state: state = state['state_dict']
        elif 'model_state_dict' in state: state = state['model_state_dict']
        state = {k[7:] if k.startswith('module.') else k:v for k,v in state.items()}
        self.model.load_state_dict(state, strict=True)
        self.model.eval()
        self.template_lock = threading.Lock()
        self.inference_lock = threading.RLock()
        self.gallery = None
        self.to_tensor = transforms.ToTensor()
        self._verify_fonts = self._load_verify_fonts()
        self._verify_cache = {}

    def _load_verify_fonts(self):
        fonts = []
        for font_name in ("simsun.ttc", "msyh.ttc", "simhei.ttf", "NotoSerifCJK-Regular.ttc"):
            try:
                fonts.append(ImageFont.truetype(font_name, 220))
            except OSError:
                continue
        return fonts

    @torch.inference_mode()
    def verify_visual_match(self, character, conv_feature):
        """
        Membandingkan fitur visual ResNet dari citra masukan terhadap templat
        referensi karakter hasil prediksi untuk mendeteksi gambar non-karakter
        (seperti coretan acak, gambar tangan, rumah, wajah, atau teks Latin).
        """
        if not self._verify_fonts:
            return None, None

        refs = self._verify_cache.get(character)
        if refs is None:
            refs = []
            for fnt in self._verify_fonts:
                canvas = Image.new("RGB", (300, 300), (255, 255, 255))
                ImageDraw.Draw(canvas).text((150, 150), character, fill=(0, 0, 0), anchor="mm", font=fnt)
                tensor = self.preprocess(canvas).unsqueeze(0).to(self.device)
                feat = self.model(tensor, None, None)["conv"][0].cpu()
                refs.append(feat)
            if len(self._verify_cache) >= 512:
                self._verify_cache.clear()
            self._verify_cache[character] = refs

        probe = conv_feature[0].cpu()
        probe_flat = probe.flatten().unsqueeze(0)
        best_mse = min(float((probe - ref).square().mean().item()) for ref in refs)
        best_cos = max(
            float(F.cosine_similarity(probe_flat, ref.flatten().unsqueeze(0)).item())
            for ref in refs
        )
        return best_cos, best_mse

    def autocrop_character(self, image, padding_ratio=0.1):
        if image.mode in ('RGBA', 'LA') or (image.mode == 'P' and 'transparency' in image.info):
            bg = Image.new('RGB', image.size, (255, 255, 255))
            if image.mode == 'P':
                image = image.convert('RGBA')
            bg.paste(image, mask=image.split()[-1])
            rgb = bg
        else:
            rgb = image.convert('RGB')

        gray = np.array(rgb.convert('L'))
        min_val, max_val = int(gray.min()), int(gray.max())
        if max_val - min_val < 30:
            return rgb

        thresh = min(240, int(min_val + (max_val - min_val) * 0.7))
        ys, xs = np.where(gray < thresh)
        if len(ys) < 10:
            return rgb

        ymin, ymax = int(ys.min()), int(ys.max())
        xmin, xmax = int(xs.min()), int(xs.max())
        w = xmax - xmin + 1
        h = ymax - ymin + 1
        size = max(w, h)
        pad = max(4, int(size * padding_ratio))

        cx = (xmin + xmax) // 2
        cy = (ymin + ymax) // 2

        half = (size // 2) + pad
        x0 = max(0, cx - half)
        y0 = max(0, cy - half)
        x1 = min(rgb.width, cx + half)
        y1 = min(rgb.height, cy + half)

        cropped = rgb.crop((x0, y0, x1, y1))
        sq_size = max(cropped.width, cropped.height)

        corners = [
            rgb.getpixel((0, 0)),
            rgb.getpixel((rgb.width - 1, 0)),
            rgb.getpixel((0, rgb.height - 1)),
            rgb.getpixel((rgb.width - 1, rgb.height - 1))
        ]
        bg_color = tuple(int(np.mean([c[i] for c in corners])) for i in range(3))

        square_im = Image.new('RGB', (sq_size, sq_size), bg_color)
        square_im.paste(cropped, ((sq_size - cropped.width) // 2, (sq_size - cropped.height) // 2))
        return square_im

    def preprocess(self, image):
        cropped = self.autocrop_character(image)
        x = self.to_tensor(cropped.resize((32, 32), Image.Resampling.BILINEAR))
        return x.sub_(0.5).div_(0.5)

    @torch.inference_mode()
    def load_templates(self):
        # Lock order: inference -> template, also safe during warmup.
        with self.inference_lock, self.template_lock:
            if self.gallery is not None: return
            check(sha(AUDIT_PATH) == AUDIT_SHA, "Template audit hash mismatch")
            needed = sorted(c for chars in self.groups.values() if len(chars)>1 for c in chars)
            with AUDIT_PATH.open(encoding='utf-8-sig', newline='') as f:
                rows = list(csv.DictReader(f))
            expected = {r['character']:r for r in rows}
            check(len(rows)==len(expected)==len(needed)==285 and set(expected)==set(needed), "Template audit mismatch")
            check(TENSOR_PATH.is_file(), "Missing verified gzsl_template_inputs.npy; run the offline exporter first")
            inputs = np.load(TENSOR_PATH, allow_pickle=False)
            check(inputs.shape == (285, 3, 32, 32) and inputs.dtype == np.dtype('<f4'), "Invalid template tensor shape or dtype")
            # Verify all original normalized inputs before extracting any features.
            for i, c in enumerate(needed):
                r = expected[c]
                check(r['stroke']==self.by_char[c]['stroke'] and r['split']==self.by_char[c]['split'], "Template label mismatch: "+c)
                check(hashlib.sha256(inputs[i].tobytes()).hexdigest()==r['normalized_pixel_sha256'], "Template tensor hash mismatch: "+c)
            gallery = {}
            for start in range(0,len(needed),4):
                chars = needed[start:start+4]
                batch = torch.from_numpy(inputs[start:start+len(chars)].copy())
                feats = self.model(batch, None, None)['conv'].cpu()
                check(bool(torch.isfinite(feats).all()), "Nonfinite gallery features")
                for c,f in zip(chars,feats): gallery[c]=f.clone()
            self.gallery = gallery

    @torch.inference_mode()
    def predict_stroke(self, image):
        seq = torch.zeros((1,1), dtype=torch.long, device=self.device)
        conv = self.model(image,None,None)['conv']
        probs = []
        for _ in range(29):
            lengths = torch.full((1,),seq.shape[1],dtype=torch.long,device=self.device)
            logits = self.model(image,lengths,seq,conv_feature=conv,test=True)['pred']
            step_probs = torch.softmax(logits[:,-1,:], dim=-1)
            max_prob, token = step_probs.max(dim=-1)
            probs.append(float(max_prob.item()))
            seq = torch.cat((seq,token[:,None]),dim=1)
            if token.item() == len(VOCAB)-1: break
        s = ''.join(VOCAB[t] for t in seq[0,1:].cpu().tolist())
        mean_prob = float(np.mean(probs)) if probs else 0.0
        min_prob = float(np.min(probs)) if probs else 0.0
        return s.split('$',1)[0], conv, '$' in s, mean_prob, min_prob

    @lru_cache(maxsize=8192)
    def nearest(self, raw):
        return nearest_stroke(raw,self.groups,self.keys)

    @torch.inference_mode()
    def recognize(self, image_path):
        with self.inference_lock:
            with Image.open(image_path) as im:
                image = self.preprocess(im).unsqueeze(0).to(self.device)
            raw, conv, eos, mean_prob, min_prob = self.predict_stroke(image)
            # Reject empty output rather than force a character for invalid input.
            check(bool(raw), "Model did not generate strokes")
            corrected,dist,ties = self.nearest(raw)
            chars = self.groups[corrected]
            mse = None
            method = 'unique_stroke'
            if len(chars)==1:
                pred = chars[0]
            else:
                self.load_templates()
                scores = (torch.stack([self.gallery[c] for c in chars])-conv[0].cpu()).square().flatten(1).mean(1)
                check(bool(torch.isfinite(scores).all()), "Nonfinite visual scores")
                best=int(scores.argmin()); pred=chars[best]; mse=float(scores[best])
                method='template_matching_simsun'
            verify_cos, verify_mse = self.verify_visual_match(pred, conv)
            return {'character':pred,'stroke_sequence':corrected,'raw_stroke_sequence':raw,
                    'confidence':None,'mean_token_prob':mean_prob,'min_token_prob':min_prob,
                    'visual_similarity':verify_cos,'verify_mse':verify_mse,
                    'edit_distance':dist,'nearest_stroke_tie_count':ties,
                    'matching_method':method,'visual_mse':mse,'eos_found':eos,
                    'candidate_split':self.by_char[pred]['split'],'candidate_count':len(self.by_char)}
