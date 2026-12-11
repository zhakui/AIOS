#ifndef AIOS_SERVICES_H
#define AIOS_SERVICES_H
#include "aios.h"

/* All services are independently callable. params_json is an object.
 * Async operations return a Run descriptor; poll with aios_run_get.
 * Supply idempotency_key for async operations. Free all outputs with aios_string_free.
 *
 * `tool.*` is the transitional alias of `callable.*`: both name the same registry, so the
 * pair exists for callers written against either. See contracts/00-glossary.md. */
#define AIOS_SERVICE(name, method) \
static inline int32_t name(const aios_client *client, const char *params_json, char **out_json) { \
    return aios_rpc(client, method, params_json, out_json); \
}

/* system / discovery */
AIOS_SERVICE(aios_system_info, "system.info")
AIOS_SERVICE(aios_system_support, "system.support")
AIOS_SERVICE(aios_system_contracts, "system.contracts")
AIOS_SERVICE(aios_app_self, "app.self")
AIOS_SERVICE(aios_app_transition, "app.transition")
AIOS_SERVICE(aios_capabilities_list, "capabilities.list")
AIOS_SERVICE(aios_capability_invoke, "capability.invoke")

/* memory */
AIOS_SERVICE(aios_memory_remember, "memory.remember")
AIOS_SERVICE(aios_memory_get, "memory.get")
AIOS_SERVICE(aios_memory_query, "memory.query")
AIOS_SERVICE(aios_memory_forget, "memory.forget")
AIOS_SERVICE(aios_memory_share, "memory.share")
AIOS_SERVICE(aios_memory_extract, "memory.extract")

/* knowledge / rag */
AIOS_SERVICE(aios_knowledge_create_collection, "knowledge.collection.create")
AIOS_SERVICE(aios_knowledge_collections, "knowledge.collection.list")
AIOS_SERVICE(aios_knowledge_share, "knowledge.collection.share")
AIOS_SERVICE(aios_knowledge_ingest, "knowledge.ingest")
AIOS_SERVICE(aios_knowledge_document, "knowledge.document.get")
AIOS_SERVICE(aios_knowledge_delete, "knowledge.document.delete")
AIOS_SERVICE(aios_knowledge_index, "knowledge.index_document")
AIOS_SERVICE(aios_knowledge_retrieve, "knowledge.retrieve")
AIOS_SERVICE(aios_object_index, "object.index")
AIOS_SERVICE(aios_object_vector_search, "object.vector_search")
AIOS_SERVICE(aios_object_search, "object.search")
AIOS_SERVICE(aios_object_derive, "object.derive")
AIOS_SERVICE(aios_rag_retrieve, "rag.retrieve")
AIOS_SERVICE(aios_rag_answer, "rag.answer")

/* models and tasks */
AIOS_SERVICE(aios_ai_generate, "ai.generate")
AIOS_SERVICE(aios_ai_embed, "ai.embed")
AIOS_SERVICE(aios_task_get, "task.get")
AIOS_SERVICE(aios_task_cancel, "task.cancel")
AIOS_SERVICE(aios_task_forget, "task.forget")

/* callables (tool.* kept as the transitional alias) */
AIOS_SERVICE(aios_tool_register, "tool.register")
AIOS_SERVICE(aios_tool_list, "tool.list")
AIOS_SERVICE(aios_tool_get, "tool.get")
AIOS_SERVICE(aios_tool_share, "tool.share")
AIOS_SERVICE(aios_tool_revoke, "tool.revoke")
AIOS_SERVICE(aios_tool_invoke, "tool.invoke")
AIOS_SERVICE(aios_tool_import_mcp, "tool.import_mcp")
AIOS_SERVICE(aios_callable_register, "callable.register")
AIOS_SERVICE(aios_callable_list, "callable.list")
AIOS_SERVICE(aios_callable_get, "callable.get")
AIOS_SERVICE(aios_callable_share, "callable.share")
AIOS_SERVICE(aios_callable_revoke, "callable.revoke")
AIOS_SERVICE(aios_callable_invoke, "callable.invoke")
AIOS_SERVICE(aios_callable_import_mcp, "callable.import_mcp")
AIOS_SERVICE(aios_artifact_get, "artifact.get")

/* skills */
AIOS_SERVICE(aios_skill_register, "skill.register")
AIOS_SERVICE(aios_skill_list, "skill.list")
AIOS_SERVICE(aios_skill_get, "skill.get")
AIOS_SERVICE(aios_skill_catalog, "skill.catalog")
AIOS_SERVICE(aios_skill_share, "skill.share")
AIOS_SERVICE(aios_skill_revoke, "skill.revoke")
AIOS_SERVICE(aios_skill_execute, "skill.execute")

/* agents, teams */
AIOS_SERVICE(aios_agent_register, "agent.register")
AIOS_SERVICE(aios_agent_list, "agent.list")
AIOS_SERVICE(aios_agent_get, "agent.get")
AIOS_SERVICE(aios_agent_share, "agent.share")
AIOS_SERVICE(aios_agent_revoke, "agent.revoke")
AIOS_SERVICE(aios_agent_run, "agent.run")
AIOS_SERVICE(aios_team_register, "team.register")
AIOS_SERVICE(aios_team_list, "team.list")
AIOS_SERVICE(aios_team_get, "team.get")
AIOS_SERVICE(aios_team_share, "team.share")
AIOS_SERVICE(aios_team_revoke, "team.revoke")
AIOS_SERVICE(aios_team_run, "team.run")
AIOS_SERVICE(aios_team_send, "team.send")
AIOS_SERVICE(aios_team_messages, "team.messages")

/* autonomous orchestration */
AIOS_SERVICE(aios_orchestrator_run, "orchestrator.run")

/* workflows */
AIOS_SERVICE(aios_workflow_register, "workflow.register")
AIOS_SERVICE(aios_workflow_list, "workflow.list")
AIOS_SERVICE(aios_workflow_definition, "workflow.definition")
AIOS_SERVICE(aios_workflow_share, "workflow.share")
AIOS_SERVICE(aios_workflow_revoke, "workflow.revoke")
AIOS_SERVICE(aios_workflow_run, "workflow.run")

/* sessions */
AIOS_SERVICE(aios_session_create, "session.create")
AIOS_SERVICE(aios_session_list, "session.list")
AIOS_SERVICE(aios_session_get, "session.get")
AIOS_SERVICE(aios_session_attach, "session.attach")
AIOS_SERVICE(aios_session_detach, "session.detach")
AIOS_SERVICE(aios_session_suspend, "session.suspend")
AIOS_SERVICE(aios_session_resume, "session.resume")
AIOS_SERVICE(aios_session_close, "session.close")
AIOS_SERVICE(aios_session_compact, "session.compact")
AIOS_SERVICE(aios_session_fork, "session.fork")

/* runs */
AIOS_SERVICE(aios_run_submit, "run.submit")
AIOS_SERVICE(aios_run_get, "run.get")
AIOS_SERVICE(aios_run_list, "run.list")
AIOS_SERVICE(aios_run_events, "run.events")
AIOS_SERVICE(aios_run_pause, "run.pause")
AIOS_SERVICE(aios_run_resume, "run.resume")
AIOS_SERVICE(aios_run_cancel, "run.cancel")
AIOS_SERVICE(aios_run_signal, "run.signal")
AIOS_SERVICE(aios_run_trace, "run.trace")
AIOS_SERVICE(aios_run_artifacts, "run.artifacts")
AIOS_SERVICE(aios_run_replay, "run.replay")
AIOS_SERVICE(aios_run_forget, "run.forget")

/* mcp */
AIOS_SERVICE(aios_mcp_servers, "mcp.servers")
AIOS_SERVICE(aios_mcp_discover, "mcp.discover")
AIOS_SERVICE(aios_mcp_request, "mcp.request")
AIOS_SERVICE(aios_mcp_close, "mcp.close")

/* storage and network */
AIOS_SERVICE(aios_storage_put, "storage.put")
AIOS_SERVICE(aios_storage_get, "storage.get")
AIOS_SERVICE(aios_storage_delete, "storage.delete")
AIOS_SERVICE(aios_network_request, "network.request")
AIOS_SERVICE(aios_network_get, "network.get")
AIOS_SERVICE(aios_network_cancel, "network.cancel")
AIOS_SERVICE(aios_network_forget, "network.forget")
AIOS_SERVICE(aios_network_status, "network.status")

/* vehicle, resources, events */
AIOS_SERVICE(aios_vehicle_read, "vehicle.read")
AIOS_SERVICE(aios_vehicle_write, "vehicle.write")
AIOS_SERVICE(aios_vehicle_subscribe, "vehicle.subscribe")
AIOS_SERVICE(aios_vehicle_unsubscribe, "vehicle.unsubscribe")
AIOS_SERVICE(aios_vehicle_climate_submit, "vehicle.climate.submit")
AIOS_SERVICE(aios_vehicle_command_get, "vehicle.command.get")
AIOS_SERVICE(aios_vehicle_vss_map, "vehicle.vss_map")
AIOS_SERVICE(aios_resource_acquire, "resource.acquire")
AIOS_SERVICE(aios_resource_renew, "resource.renew")
AIOS_SERVICE(aios_resource_release, "resource.release")
AIOS_SERVICE(aios_events_poll, "events.poll")

/* hardware capability discovery and bounded component operations */
AIOS_SERVICE(aios_hardware_capabilities, "hardware.capabilities")
AIOS_SERVICE(aios_gnss_get, "gnss.get")
AIOS_SERVICE(aios_map_route, "map.route")
AIOS_SERVICE(aios_map_search, "map.search")
AIOS_SERVICE(aios_map_geocode, "map.geocode")
AIOS_SERVICE(aios_map_reverse_geocode, "map.reverse_geocode")
AIOS_SERVICE(aios_motion_snapshot, "motion.snapshot")
AIOS_SERVICE(aios_network_link, "network.link")

/* audio / camera; the simulation is the platform's, the lease is real */
AIOS_SERVICE(aios_audio_recognize, "audio.recognize")
AIOS_SERVICE(aios_audio_speak, "audio.speak")
AIOS_SERVICE(aios_audio_capture, "audio.capture")
AIOS_SERVICE(aios_audio_play_media, "audio.play_media")
AIOS_SERVICE(aios_camera_analyze, "camera.analyze")
AIOS_SERVICE(aios_camera_capture, "camera.capture")

/* P4 control handles; frame data uses POST /v1/hardware/stream */
AIOS_SERVICE(aios_camera_stream_start, "camera.stream.start")
AIOS_SERVICE(aios_camera_stream_stop, "camera.stream.stop")
AIOS_SERVICE(aios_audio_recorder_start, "audio.recorder.start")
AIOS_SERVICE(aios_audio_recorder_stop, "audio.recorder.stop")
AIOS_SERVICE(aios_audio_player_open, "audio.player.open")
AIOS_SERVICE(aios_audio_player_play, "audio.player.play")
AIOS_SERVICE(aios_audio_player_pause, "audio.player.pause")
AIOS_SERVICE(aios_audio_player_stop, "audio.player.stop")
AIOS_SERVICE(aios_audio_player_seek, "audio.player.seek")
AIOS_SERVICE(aios_audio_player_volume, "audio.player.volume")
AIOS_SERVICE(aios_audio_player_close, "audio.player.close")
AIOS_SERVICE(aios_gnss_subscribe, "gnss.subscribe")
AIOS_SERVICE(aios_gnss_unsubscribe, "gnss.unsubscribe")
AIOS_SERVICE(aios_motion_subscribe, "motion.subscribe")
AIOS_SERVICE(aios_motion_unsubscribe, "motion.unsubscribe")
AIOS_SERVICE(aios_network_link_subscribe, "network.link.subscribe")
AIOS_SERVICE(aios_network_link_unsubscribe, "network.link.unsubscribe")
AIOS_SERVICE(aios_stream_stats, "stream.stats")

/* media blobs */
AIOS_SERVICE(aios_media_put, "media.put")
AIOS_SERVICE(aios_media_get, "media.get")
AIOS_SERVICE(aios_media_list, "media.list")
AIOS_SERVICE(aios_media_delete, "media.delete")

/* evaluation, datasets, schedules, learning, context */
AIOS_SERVICE(aios_evaluation_run, "evaluation.run")
AIOS_SERVICE(aios_evaluation_result, "evaluation.result")
AIOS_SERVICE(aios_evaluation_trend, "evaluation.trend")
AIOS_SERVICE(aios_evaluation_compare, "evaluation.compare")
AIOS_SERVICE(aios_dataset_register, "dataset.register")
AIOS_SERVICE(aios_dataset_list, "dataset.list")
AIOS_SERVICE(aios_dataset_get, "dataset.get")
AIOS_SERVICE(aios_dataset_share, "dataset.share")
AIOS_SERVICE(aios_dataset_revoke, "dataset.revoke")
AIOS_SERVICE(aios_schedule_create, "schedule.create")
AIOS_SERVICE(aios_schedule_list, "schedule.list")
AIOS_SERVICE(aios_schedule_get, "schedule.get")
AIOS_SERVICE(aios_schedule_update, "schedule.update")
AIOS_SERVICE(aios_schedule_delete, "schedule.delete")
AIOS_SERVICE(aios_learning_preferences, "learning.preferences")
AIOS_SERVICE(aios_learning_hint, "learning.hint")
AIOS_SERVICE(aios_learning_forget, "learning.forget")
AIOS_SERVICE(aios_context_build, "context.build")
AIOS_SERVICE(aios_air_quality, "air.quality")
#undef AIOS_SERVICE
#endif
