# Third-party notices

## Llama Prompt Guard 2

**Built with Llama.**

VendorIQ screens text from outside sources for prompt injection with
Meta's Llama Prompt Guard 2 86M (`meta-llama/Llama-Prompt-Guard-2-86M`,
ADR 0046). The model is not part of this repository. `make prompt-guard`
downloads it from Hugging Face, which requires accepting Meta's license,
and converts it to ONNX.

Llama 4 is licensed under the Llama 4 Community License, Copyright © Meta
Platforms, Inc. All Rights Reserved.

Any copy of the model, the converted ONNX file included, must be
distributed with the license (`LICENSE`), the acceptable use policy
(`USE_POLICY.md`) and the notice above (`NOTICE`). `make prompt-guard`
writes all three beside the model. Its use must follow the Llama 4
Acceptable Use Policy: https://www.llama.com/llama4/use-policy
