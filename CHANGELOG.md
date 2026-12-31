# Changelog

## [0.4.0](https://github.com/maziazi-labs/dekpan-harness/compare/v0.3.0...v0.4.0) (2026-12-31)


### Features

* **harness:** capture pre-gate snapshots and reconstruct A1/A2 artifacts ([#46](https://github.com/maziazi-labs/dekpan-harness/issues/46)) ([6c3e0cf](https://github.com/maziazi-labs/dekpan-harness/commit/6c3e0cf53239ace42f5780a644dd14c24fbfca56))
* **harness:** classify instructions and assemble the A1 query ([#42](https://github.com/maziazi-labs/dekpan-harness/issues/42)) ([98479fa](https://github.com/maziazi-labs/dekpan-harness/commit/98479fad8b7b1de6240dd88f2021379a08c78ca1))
* **harness:** detect loops and keep a valid snapshot during exploration ([#44](https://github.com/maziazi-labs/dekpan-harness/issues/44)) ([d0336f4](https://github.com/maziazi-labs/dekpan-harness/commit/d0336f44e44d7b6ba5afbc34ac055a8bfee79e90))
* **harness:** run one bounded gate repair with rollback ([#45](https://github.com/maziazi-labs/dekpan-harness/issues/45)) ([c54fc9d](https://github.com/maziazi-labs/dekpan-harness/commit/c54fc9da8ef850687d68be72096c54f3e18393f3))

## [0.3.0](https://github.com/maziazi-labs/dekpan-harness/compare/v0.2.0...v0.3.0) (2026-12-31)


### Features

* **dataplane:** add opt-in bounded PDF page rendering ([#37](https://github.com/maziazi-labs/dekpan-harness/issues/37)) ([c784556](https://github.com/maziazi-labs/dekpan-harness/commit/c7845568c8738df05f4e44278c4743c59172a3b3))
* **dataplane:** add standalone bounded digest helper ([#34](https://github.com/maziazi-labs/dekpan-harness/issues/34)) ([20313a2](https://github.com/maziazi-labs/dekpan-harness/commit/20313a2aaf19bb2289e41f21b5937571293c20f8))
* **dataplane:** gate missing, unchanged and invalid deliverables ([#40](https://github.com/maziazi-labs/dekpan-harness/issues/40)) ([4211d3a](https://github.com/maziazi-labs/dekpan-harness/commit/4211d3add8d211e75f502839d3fad2e24a42397b))
* **dataplane:** index authority conflicts and add bounded lookup ([#36](https://github.com/maziazi-labs/dekpan-harness/issues/36)) ([8b2cd9b](https://github.com/maziazi-labs/dekpan-harness/commit/8b2cd9b5da4aed787df6dcedcdfd23fdb8ef11fa))
* **dataplane:** rank verified coverage defects with SI scaling ([#41](https://github.com/maziazi-labs/dekpan-harness/issues/41)) ([8b5f03d](https://github.com/maziazi-labs/dekpan-harness/commit/8b5f03dc2c75a806bd7341f79ccf87aacb1659e0))
* **dataplane:** save and restore verified delta snapshots ([#38](https://github.com/maziazi-labs/dekpan-harness/issues/38)) ([4320521](https://github.com/maziazi-labs/dekpan-harness/commit/43205218d1308ba0d4698d616f3711a9ac117e71))
* **dataplane:** validate and lock the evidence register ([#39](https://github.com/maziazi-labs/dekpan-harness/issues/39)) ([6facb0f](https://github.com/maziazi-labs/dekpan-harness/commit/6facb0f36cb51c18a96c883c1590768e24b1b738))

## [0.2.0](https://github.com/maziazi-labs/dekpan-harness/compare/v0.1.0...v0.2.0) (2026-12-30)


### Features

* account for relay usage and enforce global token brakes ([#31](https://github.com/maziazi-labs/dekpan-harness/issues/31)) ([a006158](https://github.com/maziazi-labs/dekpan-harness/commit/a00615806a7de9693dc6982f9282aad3ec9d72c9))
* add authenticated local Neon proxy for PLE development ([#25](https://github.com/maziazi-labs/dekpan-harness/issues/25)) ([9b728d1](https://github.com/maziazi-labs/dekpan-harness/commit/9b728d1c3d130ad2fea2082f44ed6d249e9e315e))
* bound task I/O and stop Hermes process group on cancellation ([#28](https://github.com/maziazi-labs/dekpan-harness/issues/28)) ([a9439a1](https://github.com/maziazi-labs/dekpan-harness/commit/a9439a16c398c378245b62e23b2edd01612ee083))
* handle interrupted SSE and bounded relay retries ([#30](https://github.com/maziazi-labs/dekpan-harness/issues/30)) ([b7b908c](https://github.com/maziazi-labs/dekpan-harness/commit/b7b908c164c8f8ba77c9710de71319afb934b70b))
* route Hermes and compression through one model relay ([#27](https://github.com/maziazi-labs/dekpan-harness/issues/27)) ([30e0750](https://github.com/maziazi-labs/dekpan-harness/commit/30e075085710c5c9a71bfb0c6d42967d54a4d550))
* scaffold Dekpan on Hermes Neon with offline tests and PLE score comparison ([632df36](https://github.com/maziazi-labs/dekpan-harness/commit/632df36c16fc6581aae86d91ce5d6626b7f41f9e))


### Documentation

* keep the scaffold evaluation guide within the README ([1973e58](https://github.com/maziazi-labs/dekpan-harness/commit/1973e589ffd96fe9035177372d8aae7c0993247f))
* update README for the loopback model relay ([#29](https://github.com/maziazi-labs/dekpan-harness/issues/29)) ([2e2c853](https://github.com/maziazi-labs/dekpan-harness/commit/2e2c853245f88a061c10969474d782df89ea9f33))
