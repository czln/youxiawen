#include "ai.h"
#include "pipe.h"
#include "rime_engine.h"
#include <sddl.h>
#include <array>
#include <iostream>
#include <vector>

namespace yxw {
namespace {
class Security {
public:
    explicit Security(const Endpoint& endpoint) {
        auto acl = L"D:P(A;;GA;;;" + endpoint.sid + L")";
        if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(
                acl.c_str(), SDDL_REVISION_1, &attributes.lpSecurityDescriptor, nullptr))
            throw std::runtime_error("Cannot protect input pipe");
    }
    ~Security() { LocalFree(attributes.lpSecurityDescriptor); }
    SECURITY_ATTRIBUTES attributes{sizeof(SECURITY_ATTRIBUTES), nullptr, FALSE};
};

// All librime calls run on this one thread. Each connection owns its Rime
// session and at most one prediction. Disconnecting invalidates both.
class Connection {
public:
    Connection(const Endpoint& endpoint, Security& security, bool first) {
        pipe_.reset(CreateNamedPipeW(endpoint.name.c_str(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | (first ? FILE_FLAG_FIRST_PIPE_INSTANCE : 0),
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_UNLIMITED_INSTANCES, sizeof(Reply), sizeof(Request), 0, &security.attributes));
        if (!pipe_ || !event_) throw std::runtime_error("Cannot create input pipe");
        io_.hEvent = event_.get();
        if (!ConnectNamedPipe(pipe_.get(), &io_)) {
            auto error = GetLastError();
            if (error == ERROR_PIPE_CONNECTED) SetEvent(event_.get());
            else if (error == ERROR_IO_PENDING) pending_ = true;
            else throw std::runtime_error("Cannot accept connection");
        }
    }
    ~Connection() {
        // A synchronous pipe failure can leave Internal at STATUS_PENDING
        // without ever queuing an operation or signalling the event.
        if (pending_) {
            CancelIoEx(pipe_.get(), &io_);
            DWORD ignored;
            GetOverlappedResult(pipe_.get(), &io_, &ignored, TRUE);
        }
        if (id_) engine_->close(id_);
    }
    bool listening() const { return phase_ == Phase::connect; }
    HANDLE event() const { return event_.get(); }

    bool advance(RimeEngine& engine, AiQueue& ai) {
        // The server dispatches advance only after this event was signalled.
        pending_ = false;
        DWORD size = 0;
        if (phase_ != Phase::connect && !GetOverlappedResult(pipe_.get(), &io_, &size, FALSE))
            return false;
        io_ = {};
        io_.hEvent = event_.get();
        ResetEvent(event_.get());
        if (phase_ == Phase::read) {
            if (size != sizeof(Request) || !process(engine, ai)) return false;
            phase_ = Phase::write;
            return submitted(WriteFile(pipe_.get(), &reply_, sizeof(reply_), nullptr, &io_));
        }
        if (phase_ == Phase::write && size != sizeof(Reply)) return false;
        phase_ = Phase::read;
        return submitted(ReadFile(pipe_.get(), &request_, sizeof(request_), nullptr, &io_));
    }

private:
    bool submitted(BOOL complete) {
        pending_ = !complete && GetLastError() == ERROR_IO_PENDING;
        return complete || pending_;
    }

    bool process(RimeEngine& engine, AiQueue& ai) {
        const auto& r = request_;
        if (r.version != kProtocol || r.prefix[600] || r.suffix[300]) return false;
        const auto status = ai.status();
        if (r.action == Action::hello) {
            reply_ = {};
        } else if (r.action == Action::suggest) {
            prediction_.reset();
            reply_ = current_;
            reply_.revision = r.revision;
            if ((status == AiStatus::ready || status == AiStatus::loading) &&
                (r.prefix[0] || current_.count) && current_.page == 0 && !current_.highlighted) {
                prediction_ = std::make_shared<Prediction>();
                prediction_->context = r;
                if (r.key) {
                    ULONG pid = 0;
                    if (GetNamedPipeClientProcessId(pipe_.get(), &pid)) prediction_->clientPid = pid;
                }
                prediction_->result = reply_;
                if (id_ && current_.composing()) prediction_->pinyin = engine.input(id_);
                ai.submit(prediction_);
                reply_.pending = 1;
                reply_.ranking = prediction_->ranking;
            }
        } else if (r.action == Action::poll) {
            reply_ = current_;
            if (prediction_ && prediction_->context.revision == r.revision) {
                reply_.revision = r.revision;
                if (prediction_->complete || prediction_->superseded || status == AiStatus::off ||
                    prediction_->settings != ai.version()) {
                    if (prediction_->complete && !prediction_->superseded && status == AiStatus::ready &&
                        prediction_->settings == ai.version())
                        reply_ = prediction_->result;
                    prediction_.reset();
                } else {
                    reply_.pending = 1;
                    if (prediction_->rankReady)
                        std::copy_n(prediction_->order, kPageSize, reply_.order);
                    else {
                        if (prediction_->provisionalReady)
                            std::copy_n(prediction_->provisional, kPageSize, reply_.order);
                        reply_.ranking = prediction_->ranking;
                    }
                }
            }
        } else if (r.action == Action::key || r.action == Action::clear || r.action == Action::select ||
                   r.action == Action::selectAbsolute) {
            if (r.action == Action::selectAbsolute && !current_.hasCandidate(r.key)) return false;
            prediction_.reset();
            if (!id_) {
                engine_ = &engine;
                id_ = engine.open();
                if (!id_) return false;
            }
            reply_ = engine.process(id_, r);
            current_ = reply_;
            std::fill(std::begin(current_.commit), std::end(current_.commit), 0);
            current_.handled = 0;
        } else return false;
        reply_.ai = ai.status();
        reply_.cuda = reply_.ai == AiStatus::ready && ai.cuda();
        // A first letter can warm a new editor context, but it never waits
        // for inference and never gets a prediction or a reordered menu.
        reply_.prefetch = reply_.ai == AiStatus::ready && ai.rerankEnabled() &&
                          reply_.count > 1 && reply_.preedit[0] && !reply_.preedit[1];
        request_ = {};
        return true;
    }

    enum class Phase { connect, read, write } phase_ = Phase::connect;
    Handle pipe_, event_{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
    OVERLAPPED io_{};
    bool pending_ = false;
    RimeEngine* engine_ = nullptr;
    RimeSessionId id_ = 0;
    Request request_;
    Reply reply_, current_;
    std::shared_ptr<Prediction> prediction_;
};

int serve() {
    if (!standardProcess()) return 1;
    const auto home = moduleFolder();
    Endpoint endpoint(home);
    Security security(endpoint);
    // Atomically win the first instance before opening the shared user database.
    std::unique_ptr<RimeEngine> engine;
    std::vector<std::unique_ptr<Connection>> connections;
    connections.push_back(std::make_unique<Connection>(endpoint, security, true));
    engine = std::make_unique<RimeEngine>(home / L"rime.dll", home / L"Resources/Profile",
                                          userFolder() / L"Rime");
    engine->keepSchemaLoaded();
    AiQueue ai;
    for (;;) {
        std::array<HANDLE, MAXIMUM_WAIT_OBJECTS> events{};
        bool accepting = false;
        for (size_t i = 0; i < connections.size(); ++i) {
            events[i] = connections[i]->event();
            accepting |= connections[i]->listening();
        }
        if (!accepting && connections.size() < events.size()) {
            connections.push_back(std::make_unique<Connection>(endpoint, security, false));
            continue;
        }
        auto index = WaitForMultipleObjects(DWORD(connections.size()), events.data(), FALSE,
                                             connections.size() == 1 && accepting ? 8000 : INFINITE);
        if (index == WAIT_TIMEOUT) return 0;
        if (index >= connections.size()) throw std::runtime_error("Input event wait failed");
        if (!connections[index]->advance(*engine, ai))
            connections.erase(connections.begin() + index);
    }
}
}  // namespace
}  // namespace yxw

int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR, int) try {
    return yxw::serve();
} catch (const std::exception& error) {
    std::cerr << "Engine startup failed: " << error.what() << " (" << GetLastError() << ")\n";
    return 1;
}
