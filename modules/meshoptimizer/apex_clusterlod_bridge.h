/**************************************************************************/
/*  apex_clusterlod_bridge.h                                              */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "servers/rendering/renderer_rd/apex/apex_clusterlod_api.h"

bool flintwake_apex_build_cluster_lod_dag(const RendererRD::ApexClodBuildInput &p_input, RendererRD::ApexClodBuildOutput &r_output);
