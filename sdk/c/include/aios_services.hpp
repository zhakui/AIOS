#ifndef AIOS_SERVICES_HPP
#define AIOS_SERVICES_HPP
#include "aios.hpp"
#include <utility>

namespace aios {
class PlatformService {
protected:
    const Client& client_;
    std::string namespace_;
public:
    PlatformService(const Client& client, std::string ns) : client_(client), namespace_(std::move(ns)) {}
    std::string call(const std::string& action, const std::string& params = "{}") const {
        return client_.call(namespace_ + "." + action, params);
    }
};
#define AIOS_METHOD(name, action) std::string name(const std::string& json = "{}") const { return call(action, json); }
class Memory : public PlatformService { public:
    explicit Memory(const Client& c) : PlatformService(c, "memory") {}
    AIOS_METHOD(remember, "remember") AIOS_METHOD(get, "get") AIOS_METHOD(query, "query")
    AIOS_METHOD(share, "share") AIOS_METHOD(forget, "forget") AIOS_METHOD(extract, "extract")
};
class Knowledge : public PlatformService { public:
    explicit Knowledge(const Client& c) : PlatformService(c, "knowledge") {}
    AIOS_METHOD(createCollection, "collection.create") AIOS_METHOD(collections, "collection.list")
    AIOS_METHOD(share, "collection.share") AIOS_METHOD(ingest, "ingest") AIOS_METHOD(document, "document.get")
    AIOS_METHOD(remove, "document.delete") AIOS_METHOD(index, "index_document") AIOS_METHOD(retrieve, "retrieve")
};
class RAG : public PlatformService { public:
    explicit RAG(const Client& c) : PlatformService(c, "rag") {}
    AIOS_METHOD(retrieve, "retrieve") AIOS_METHOD(answer, "answer")
};
class ToolRegistry : public PlatformService { public:
    explicit ToolRegistry(const Client& c) : PlatformService(c, "tool") {}
    AIOS_METHOD(registerTool, "register") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get")
    AIOS_METHOD(share, "share") AIOS_METHOD(revoke, "revoke") AIOS_METHOD(invoke, "invoke") AIOS_METHOD(importMCP, "import_mcp")
};
class Skills : public PlatformService { public:
    explicit Skills(const Client& c) : PlatformService(c, "skill") {}
    AIOS_METHOD(registerSkill, "register") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get")
    AIOS_METHOD(share, "share") AIOS_METHOD(revoke, "revoke") AIOS_METHOD(execute, "execute")
};
class Runs : public PlatformService { public:
    explicit Runs(const Client& c) : PlatformService(c, "run") {}
    AIOS_METHOD(submit, "submit") AIOS_METHOD(get, "get") AIOS_METHOD(list, "list")
    AIOS_METHOD(events, "events") AIOS_METHOD(cancel, "cancel") AIOS_METHOD(pause, "pause") AIOS_METHOD(resume, "resume")
    AIOS_METHOD(trace, "trace") AIOS_METHOD(artifacts, "artifacts") AIOS_METHOD(replay, "replay") AIOS_METHOD(signal, "signal") AIOS_METHOD(forget, "forget")
};
class Callables : public PlatformService { public:
    explicit Callables(const Client& c) : PlatformService(c, "callable") {}
    AIOS_METHOD(registerTool, "register") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get")
    AIOS_METHOD(share, "share") AIOS_METHOD(revoke, "revoke") AIOS_METHOD(invoke, "invoke") AIOS_METHOD(importMCP, "import_mcp")
    // `tool` is the transitional alias of this namespace: ToolRegistry and Callables are
    // the same registry under two names (contracts/00-glossary.md).
};
class Artifacts : public PlatformService { public:
    explicit Artifacts(const Client& c) : PlatformService(c, "artifact") {}
    // Paging a spilled tool result back into a model context; see aios_artifact_get.
    AIOS_METHOD(get, "get")
};
class Media : public PlatformService { public:
    explicit Media(const Client& c) : PlatformService(c, "media") {}
    AIOS_METHOD(put, "put") AIOS_METHOD(get, "get") AIOS_METHOD(list, "list") AIOS_METHOD(remove, "delete")
};
class Agents : public PlatformService { public:
    explicit Agents(const Client& c) : PlatformService(c, "agent") {}
    AIOS_METHOD(registerAgent, "register") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get") AIOS_METHOD(run, "run")
};
class Teams : public PlatformService { public:
    explicit Teams(const Client& c) : PlatformService(c, "team") {}
    AIOS_METHOD(registerTeam, "register") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get") AIOS_METHOD(run, "run")
    AIOS_METHOD(send, "send") AIOS_METHOD(messages, "messages")
};
class Workflows : public PlatformService { public:
    explicit Workflows(const Client& c) : PlatformService(c, "workflow") {}
    AIOS_METHOD(registerWorkflow, "register") AIOS_METHOD(list, "list") AIOS_METHOD(definition, "definition")
    AIOS_METHOD(share, "share") AIOS_METHOD(revoke, "revoke") AIOS_METHOD(run, "run")
};
class Sessions : public PlatformService { public:
    explicit Sessions(const Client& c) : PlatformService(c, "session") {}
    AIOS_METHOD(create, "create") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get") AIOS_METHOD(attach, "attach")
    AIOS_METHOD(detach, "detach") AIOS_METHOD(suspend, "suspend") AIOS_METHOD(resume, "resume")
    AIOS_METHOD(close, "close") AIOS_METHOD(compact, "compact") AIOS_METHOD(fork, "fork")
};
class Evaluation : public PlatformService { public:
    explicit Evaluation(const Client& c) : PlatformService(c, "evaluation") {}
    AIOS_METHOD(run, "run") AIOS_METHOD(result, "result") AIOS_METHOD(trend, "trend") AIOS_METHOD(compare, "compare")
};
class Datasets : public PlatformService { public:
    explicit Datasets(const Client& c) : PlatformService(c, "dataset") {}
    AIOS_METHOD(registerDataset, "register") AIOS_METHOD(list, "list") AIOS_METHOD(get, "get")
    AIOS_METHOD(share, "share") AIOS_METHOD(revoke, "revoke")
};
/* Other namespaces remain available via PlatformService(client, "mcp"/"context"/"network"/"vehicle"/"storage"/"schedule"/"learning"). */
#undef AIOS_METHOD
}
#endif
