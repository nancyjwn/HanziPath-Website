"""Small parity check using the original CASIA Testmdb; not an accuracy test."""
import argparse
import csv
import json
import tempfile
import time
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--lmdb', required=True, type=Path)
    a = p.parse_args()
    if not a.lmdb.exists():
        p.error('LMDB path not found')
    import lmdb
    from ai_model.inference import HandwritingRecognizer
    root = Path(__file__).resolve().parent
    with (root/'ai_model/data/parity_cases_gzsl.csv').open(encoding='utf-8-sig',newline='') as f:
        cases = list(csv.DictReader(f))
    model = HandwritingRecognizer()
    print('Preparing verified SimSun gallery...', flush=True)
    model.load_templates()
    env = lmdb.open(str(a.lmdb.resolve()), subdir=a.lmdb.is_dir(), readonly=True, lock=False, readahead=False, meminit=False)
    results=[]
    try:
        with env.begin(write=False) as txn, tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'image.bin'
            for r in cases:
                idx=int(r['lmdb_index'])
                label=txn.get(('label-%09d'%idx).encode())
                raw=txn.get(('image-%09d'%idx).encode())
                if label is None or label.decode('utf-8')!=r['ground_truth'] or raw is None:
                    raise ValueError('LMDB sample mismatch: '+str(idx))
                path.write_bytes(raw)
                start=time.perf_counter()
                pred=model.recognize(path)
                ms=(time.perf_counter()-start)*1000
                match=all([pred['raw_stroke_sequence']==r['stroke_raw'],pred['stroke_sequence']==r['stroke_corrected'],pred['character']==r['prediction'],pred['matching_method']==r['status'],pred['edit_distance']==int(r['edit_distance']),pred['nearest_stroke_tie_count']==int(r['nearest_stroke_tie_count'])])
                rr={'lmdb_index':idx,'split':r['split'],'ground_truth':r['ground_truth'],'offline_prediction':r['prediction'],'website_module_prediction':pred['character'],'offline_raw_stroke':r['stroke_raw'],'website_raw_stroke':pred['raw_stroke_sequence'],'offline_corrected_stroke':r['stroke_corrected'],'website_corrected_stroke':pred['stroke_sequence'],'matching_method':pred['matching_method'],'parity':match,'module_latency_ms':ms}
                results.append(rr)
                print(json.dumps(rr,ensure_ascii=False),flush=True)
    finally:
        env.close()
    report={'test_type':'module parity only; NOT independent accuracy, API or UI test','cases':len(results),'parity_passed':sum(r['parity'] for r in results),'details':results}
    output=root/'gzsl_parity_report.json'
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('Parity: %d/%d | %s'%(report['parity_passed'],report['cases'],output))
    if report['parity_passed']!=report['cases']:
        raise SystemExit(1)


if __name__=='__main__': main()
