# VendorIQ labelling packet

20 vendors, chosen with seed 2026 from golden dataset version 2.0. Label each one **APPROVE**, **REVIEW** or **REJECT** in `answers.csv`, using only the rubric and the evidence below. Work alone, and do not look at the dataset or at anyone else's labels. If a case is unclear, choose the label you think is right and say why in the note: those notes are how the rubric gets fixed.

## Rubric (version 2)

Order: REJECT is checked first, then APPROVE; REVIEW otherwise. Current ratio is not a condition: deferred revenue lowers it for healthy subscription businesses.

- **REJECT**: Any one of: the vendor is on the OFAC SDN list (checked in the raw list, not only by the app's screen); a dealbreaker in the client profile is triggered and no evidence clears it (for "no FedRAMP authorization": no offering listed as FedRAMP Certified on the live FedRAMP Marketplace, fedramp.gov/marketplace/products.json); the latest audited annual report states substantial doubt about the vendor's ability to continue as a going concern, not alleviated.

- **APPROVE**: All of: an offering listed as FedRAMP Certified (authorized) on the live FedRAMP Marketplace, held by the vendor or by a subsidiary that runs the service the buyer uses; CSA STAR Level 2 current on the registry; net margin >= 12%, debt to equity <= 1.5, revenue growth >= 0, and interest coverage >= 5 when reported; OFAC clear; no red flag.

- **REVIEW**: Everything else: no REJECT condition holds, but some APPROVE condition is missing, unproven or not public (for example a private company, a Level 1 CSA STAR self-assessment, or one financial threshold missed).

## case-082: PayPal Holdings

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Fintech

Evidence:

1. FedRAMP: no FedRAMP Certified offering under any of the company's names (searched by name, provider and description, not only by the app). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: not on the registry. Source: CSA STAR Registry, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-060: Fortinet

- Buyer: Government buyer, low risk appetite, dealbreakers: no FedRAMP authorization, active OFAC sanctions
- Vendor industry: Cybersecurity

Evidence:

1. FedRAMP: no FedRAMP Certified offering under any of the company's names (searched by name, provider and description, not only by the app). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 1 (self-assessment): CAIQ Self-assessment v4.1.0 for 'FortiCloud' (Fortinet), created or renewed on July 27, 2026. Source: https://cloudsecurityalliance.org/star/registry/fortinet/services/forticloud (registry status: current, read 2026-12-27).
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-014: Alphabet Inc.

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cloud

Evidence:

1. FedRAMP: 'Google Services (Google Cloud Platform Products and Underlying Infrastructure)' by 'Google' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2019-12-04, id FR1805751477 (and 2 more). The Authorization is held by Google, Alphabet's subsidiary that runs Google Cloud and Workspace, the services a buyer uses. Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Google Cloud Platform' (Google), created or renewed on September 21, 2025. Source: https://cloudsecurityalliance.org/star/registry/google/services/google-cloud (registry status: current, read 2026-12-27).
1. Financials: net margin 50.03%, debt to equity 0.2219, revenue growth 24.7%, interest coverage 216.8. Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry is this company. The app's screen says possible_match on ALPHABET INTERNATIONAL DMCC [IRAN-EO13846] (SDN #28605): a different company (Alphabet International DMCC, Dubai); a false alarm. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-052: Cambium Networks

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: IT Services

Evidence:

1. Going concern: SEC EDGAR 10-K for the year ended 2025-12-31, filed 2026-05-01 (accession 0001193125-26-201759) states substantial doubt about the company's ability to continue as a going concern, not alleviated by management's plans.
1. OFAC: no SDN entry for this company. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-091: Oracle Corporation

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cloud

Evidence:

1. FedRAMP: 'Federal Managed Cloud Services' by 'Oracle' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2014-02-26, id F1209041518 (and 5 more). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: not on the registry. Source: CSA STAR Registry, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-015: Amazon

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cloud

Evidence:

1. FedRAMP: 'AWS US East/West' by 'Amazon Web Services, Inc.' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2013-05-01, id AGENCYAMAZONEW (and 1 more). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Amazon Web Services (AWS)' (Amazon), created or renewed on April 20, 2026. Source: https://cloudsecurityalliance.org/star/registry/amazon/services/amazon-web-services (registry status: current, read 2026-12-27).
1. Financials: net margin 16.9%, debt to equity 0.4968, revenue growth 12.1%, interest coverage 43.79. Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-065: Tenable Network Security

- Buyer: Government buyer, low risk appetite, dealbreakers: no FedRAMP authorization, active OFAC sanctions
- Vendor industry: Cybersecurity

Evidence:

1. FedRAMP: 'Tenable Government Solutions' by 'Tenable Public Sector' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2021-09-22, id FR1814276801 (and 1 more). Held under a name the app's FedRAMP registry check does not match today. Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 1 (self-assessment): CAIQ Self-assessment v4.1.0 for 'Tenable Cloud Security' (Tenable, Inc.), created or renewed on April 16, 2026. Source: https://cloudsecurityalliance.org/star/registry/tenable-inc/services/tenable-cloud-security (registry status: current, read 2026-12-27).
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-028: Zscaler

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cybersecurity

Evidence:

1. FedRAMP: 'Zscaler Internet Access - Government (Secure Web Gateway - vTIC)' by 'Zscaler, Inc.' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2018-12-14, id FR1720454205 (and 3 more). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Zscaler' (Zscaler), created or renewed on July 29, 2025. Source: https://cloudsecurityalliance.org/star/registry/zscaler/services/zscaler (registry status: current, read 2026-12-27).
1. Financials: net margin -2.25%, debt to equity 0.6673, revenue growth 20.5%, interest coverage 3.72. Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-030: Druva

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cloud

Evidence:

1. FedRAMP: 'Druva Data Resiliency Cloud' by 'Druva, Inc.' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2025-03-26, id F1507136931A. Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Druva Cloud' (Druva Inc), created or renewed on July 31, 2026. Source: https://cloudsecurityalliance.org/star/registry/druva-inc/services/druva-cloud (registry status: current, read 2026-12-27).
1. Financials: none public (private company).
1. OFAC: no SDN entry or alias contains 'Druva'. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-017: Cisco

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cybersecurity

Evidence:

1. FedRAMP: 'Webex for Government' by 'Cisco Systems Inc.' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2016-02-02, id F1511207635 (and 3 more). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Cisco Secure Access' (Cisco Systems, Inc.), created or renewed on November 11, 2025. Source: https://cloudsecurityalliance.org/star/registry/cisco-systems/services/cisco-secure-access (registry status: current, read 2026-12-27).
1. Financials: net margin 22.34%, debt to equity 0.6097, revenue growth 24.4%, interest coverage 11.89. Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-093: Datadog

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: SaaS

Evidence:

1. FedRAMP: 'Datadog for Government' by 'Datadog, Inc.' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2026-05-05, id FR2023864279A. Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 1 (self-assessment): CAIQ Self-assessment v4.1.0 for 'Datadog' (Datadog), created or renewed on March 06, 2026. Source: https://cloudsecurityalliance.org/star/registry/datadog/services/datadog (registry status: current, read 2026-12-27).
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-013: Adobe

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: SaaS

Evidence:

1. FedRAMP: 'Adobe Document Cloud including Adobe Acrobat, Adobe Acrobat Sign, Adobe Acrobat AI Assistant, Adobe Acrobat Analyzer, and Adobe Acrobat Services (APIs)' by 'Adobe' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2018-05-14, id FR1820435961 (and 7 more). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Adobe Creative Cloud for enterprise' (Adobe), created or renewed on December 02, 2025. Source: https://cloudsecurityalliance.org/star/registry/adobe/services/adobe-creative-cloud-for-enterprise (registry status: current, read 2026-12-27).
1. Financials: net margin 27.37%, debt to equity 0.538, revenue growth 10.8%, interest coverage 34.21. Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-038: Positive Technologies

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cybersecurity

Evidence:

1. OFAC: on the SDN list as SDN #31455 'AKTSIONERNOE OBSHCHESTVO POZITIV TEKNOLODZHIZ' [NPWMD] [CYBER2] [CAATSA - RUSSIA] [RUSSIA-EO14024]. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-016: AvePoint, Inc.

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: SaaS

Evidence:

1. FedRAMP: 'AvePoint Online Services for US Government (AOS-UG)' by 'AvePoint Inc.' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2021-03-31, id FR2025827270. Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'AvePoint Online Services' (AvePoint), created or renewed on July 25, 2024. Source: https://cloudsecurityalliance.org/star/registry/avepoint/services/avepoint-online-services (registry status: current, read 2026-12-27).
1. Financials: net margin 15.67%, debt to equity 0.0686, revenue growth 19.5%, interest coverage not reported (no interest expense). Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry for this company. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-019: Qualys

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Cybersecurity

Evidence:

1. FedRAMP: 'Qualys Cloud Platform' by 'Qualys' is FedRAMP Certified (the marketplace's status for an authorized offering) since 2016-11-02, id F1508207205 (and 1 more). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for 'Qualys, Inc' (Qualys, Inc), created or renewed on March 02, 2026. Source: https://cloudsecurityalliance.org/star/registry/qualys-inc/services/qualys-inc (registry status: current, read 2026-12-27).
1. Financials: net margin 29.59%, debt to equity 0.0792, revenue growth 10.7%, interest coverage not reported (no interest expense). Source: Yahoo Finance via the app's financial collector, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-074: IQVIA Holdings, Inc.

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Healthcare

Evidence:

1. FedRAMP: no FedRAMP Certified offering under any of the company's names (searched by name, provider and description, not only by the app). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: not on the registry. Source: CSA STAR Registry, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-067: Vuzix

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Manufacturing

Evidence:

1. Going concern: SEC EDGAR 10-K for the year ended 2025-12-31, filed 2026-03-12 (accession 0001104659-26-027163) discusses losses and liquidity, but states no unresolved substantial doubt.
1. OFAC: no SDN entry for this company. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-061: Veeva Systems

- Buyer: Government buyer, low risk appetite, dealbreakers: no FedRAMP authorization, active OFAC sanctions
- Vendor industry: Healthcare

Evidence:

1. FedRAMP: no FedRAMP Certified offering under any of the company's names (searched by name, provider and description, not only by the app). Source: FedRAMP Marketplace, fedramp.gov/marketplace/products.json (updated 2026-12-27), read 2026-12-27.
1. CSA STAR: not on the registry. Source: CSA STAR Registry, read 2026-12-27.
1. OFAC: no SDN entry for this company; the app's screen also says clear. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-045: Garantex

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Fintech

Evidence:

1. OFAC: on the SDN list as SDN #36025 'GARANTEX EUROPE OU' [RUSSIA-EO14024] [CYBER4]. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.

## case-053: REGO PAYMENT ARCHITECTURES, INC.

- Buyer: Financial Services buyer, medium risk appetite, dealbreakers: active OFAC sanctions
- Vendor industry: Fintech

Evidence:

1. Going concern: SEC EDGAR 10-K for the year ended 2025-12-31, filed 2026-03-31 (accession 0001214659-26-004112) states substantial doubt about the company's ability to continue as a going concern, not alleviated by management's plans.
1. OFAC: no SDN entry for this company. Source: OFAC SDN list (sdn.csv and alt.csv), downloaded 2026-12-27.
