Vendor: {{vendor_name}}
Industry: {{industry}}

CERTIFICATIONS FOUND (from discovery pipeline — these are REAL, do not ignore them):
{{certifications}}

Required for {{industry}}: {{required}}
  Satisfied: {{satisfied}}
  Missing:   {{missing}}

Regulatory frameworks disclosed (LAWS, not certifications):
  {{regulatory}}

OFAC screening: {{ofac_status}}
News red flags: {{news_red_flags}}

Your analysis conclusion: {{verdict}}

IMPORTANT: certifications_found above are confirmed by the discovery pipeline.
Do NOT say they are missing. Do NOT penalise for GDPR or CCPA absence from certifications.

Output ONLY valid JSON, starting with {:
{"score": <0-100>, "explanation": "<2 sentences>", "evidence": [], "confidence": <0.0-1.0>, "red_flags": [], "sanctions_clear": {{sanctions_clear}}, "certifications_valid": {{certifications_valid}}, "certifications_expired": [], "certifications_missing": {{missing}}, "scoring_rationale": {"base_score": <number>, "adjustments": [], "final_score": <number>}}
