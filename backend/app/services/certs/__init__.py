"""
Certification discovery from a vendor's own pages and filings (ADR 0020).

    fetch     -> the vendor's trust and security pages, then web search
    patterns  -> passages that name a tracked certification (no LLM)
    judge     -> a small model decides which passages are the vendor's own,
                 current certifications, quoting its evidence; the quote is
                 checked against the page before anything is accepted
"""
