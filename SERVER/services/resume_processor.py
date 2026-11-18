import time
from fastapi import HTTPException
from services.resume_extraction import extract_text_preserving_layout, extract_resume_json

def process_resume_file(file_path: str) -> dict:
    """
    Process a resume PDF or DOCX file and return extracted data.
    
    Args:
        file_path: Path to the uploaded resume PDF or DOCX
        
    Returns:
        dict: Extracted resume data
    """
    full_text = extract_text_preserving_layout(file_path, include_page_markers=True)
    # print("full_text",full_text)
    
    if not full_text:
        raise HTTPException(status_code=400, detail="Empty or unreadable file")

    _t_start = time.perf_counter()
    extracted_data = extract_resume_json(full_text)
    _elapsed = time.perf_counter() - _t_start

    if not extracted_data:
        raise HTTPException(status_code=500, detail="Failed to extract data using LLM after retries.")
        
    import json
    print("\n=== FINAL PROCESSED RESUME JSON ===")
    print(json.dumps(extracted_data, indent=4))
    print(f"\n⏱  JSON extraction took {_elapsed:.2f}s  ({file_path.rsplit('/', 1)[-1].rsplit(chr(92), 1)[-1]})")
    return extracted_data
