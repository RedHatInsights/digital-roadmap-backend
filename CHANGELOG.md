# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Release headings match this repository's tags (`YYYY-MM-DD.NN`).

## [Unreleased]

### Added

### Changed
#### Backend
- [RHINENG-27433] Make the trusted proxy list a deployment setting,
  `FORWARDED_ALLOW_IPS`, instead of a hardcoded uvicorn flag. The default is
  unchanged at `*`; narrowing it per environment is an app-interface edit.

### Deprecated

### Removed

### Fixed

### Security

## [2026-09-22.1] - Sprint 45 Release

### Added
#### Backend
- [RHINENG-30473] Add v2 API with paginated systems endpoints

#### Frontend
- [RHINENG-30044] Add build tools and a sat stream tekton pipeline
