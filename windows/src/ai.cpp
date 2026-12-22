#include "ai.h"
#include "settings.h"
#include <json.hpp>
#include <chrono>
#include <deque>

namespace yxw {
namespace {
using json = nlohmann::json;
using namespace std::chrono_literals;

uint64_t settingsVersion(const fs::path& path) {
    WIN32_FILE_ATTRIBUTE_DATA attributes{};
    if (!GetFileAttributesExW(path.c_str(), GetFileExInfoStandard, &attributes)) return 0;
    auto& stamp = attributes.ftLastWriteTime;
    return (uint64_t(stamp.dwHighDateTime) << 32) | stamp.dwLowDateTime;
}

class Worker {
public:
    Worker(const fs::path& config, uint64_t version, std::mutex& mutex,
           std::condition_variable& wake)
        : config_(config), version_(version), mutex_(mutex), wake_(wake) {}
    ~Worker() {
        input_.reset();
        if (process_) WaitForSingleObject(process_.get(), 300);
        // The job also owns llama-server, including when Python failed to boot.
        job_.reset();
        if (reader_.joinable()) reader_.join();
    }

    bool start(const std::atomic_bool& stop, std::atomic_bool& cuda) {
        const auto root = moduleFolder() / L"Resources/AI";
        auto exe = root / L"python/python.exe";
        auto command = L"\"" + exe.wstring() + L"\" -I -B -S \"" +
                       (root / L"tools/worker.py").wstring() + L"\" --stream";
        job_.reset(CreateJobObjectW(nullptr, nullptr));
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits{};
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!job_ || !SetInformationJobObject(job_.get(), JobObjectExtendedLimitInformation,
                                               &limits, sizeof(limits))) return false;
        SECURITY_ATTRIBUTES sa{sizeof(sa), nullptr, TRUE};
        HANDLE reader = nullptr, writer = nullptr;
        if (!CreatePipe(&reader, &writer, &sa, 65536)) return false;
        Handle in(reader);
        input_.reset(writer);
        if (!CreatePipe(&reader, &writer, &sa, 8192)) return false;
        output_.reset(reader);
        Handle out(writer);
        Handle err(CreateFileW(L"NUL", GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                               &sa, OPEN_EXISTING, 0, nullptr));
        if (!err || !SetHandleInformation(input_.get(), HANDLE_FLAG_INHERIT, 0) ||
            !SetHandleInformation(output_.get(), HANDLE_FLAG_INHERIT, 0)) return false;
        STARTUPINFOW si{};
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdInput = in.get();
        si.hStdOutput = out.get();
        si.hStdError = err.get();
        PROCESS_INFORMATION pi{};
        if (!CreateProcessW(exe.c_str(), command.data(), nullptr, nullptr, TRUE,
                            CREATE_NO_WINDOW | CREATE_SUSPENDED, nullptr, root.c_str(), &si, &pi))
            return false;
        process_.reset(pi.hProcess);
        Handle thread(pi.hThread);
        in.reset();
        out.reset();
        if (!AssignProcessToJobObject(job_.get(), pi.hProcess) ||
            ResumeThread(thread.get()) == DWORD(-1)) {
            TerminateProcess(pi.hProcess, 1);
            return false;
        }
        reader_ = std::thread([this] { receive(); });
        const auto result = read(90000, stop);
        cuda = result.value("backend", "") == "cuda";
        return result.value("ready", false);
    }

    void predict(const std::shared_ptr<Prediction>& task, uint64_t id, const std::atomic_bool& stop) {
        auto& job = *task;
        Reply& out = job.result;
        json data = {{"id", id}, {"prefix", utf8(job.context.prefix)},
                     {"suffix", utf8(job.context.suffix)}, {"pinyin", job.pinyin}};
        for (uint32_t i = 0; i < out.count; ++i)
            data["candidates"].push_back(utf8(out.candidates[i]));
        std::string line = data.dump() + "\n";
        DWORD count = 0;
        if (line.size() > 32768 || !WriteFile(input_.get(), line.data(), DWORD(line.size()),
                                               &count, nullptr) || count != line.size())
            throw std::runtime_error("Worker unavailable");
        json result;
        for (;;) {
            result = read(15000, stop, &task);
            if (result.is_null()) return;
            auto received = result.at("id").get<uint64_t>();
            if (received < id) continue; // A canceled completion was already in the pipe.
            if (received != id) throw std::runtime_error("Unexpected reply");
            auto stage = result.value("stage", "");
            bool provisional = stage == "provisional";
            if (!provisional && stage != "rank") break;
            if (job.rankReady || (provisional && job.provisionalReady)) continue;
            Reply reordered = out;
            if (result.contains("order")) {
                auto order = result.at("order").get<std::vector<unsigned>>();
                if (order.size() == out.count) {
                    std::copy(order.begin(), order.end(), reordered.order);
                    if (!reordered.valid()) reordered = out;
                }
            }
            if (provisional) {
                std::copy_n(reordered.order, kPageSize, job.provisional);
                job.provisionalReady = true;
                continue;
            }
            out = reordered;
            // Published once. Never expose a Reply while its ghost text is being written.
            std::copy_n(out.order, kPageSize, job.order);
            job.rankReady = true;
            job.notify();
        }
        auto text = wide(result.value("text", ""));
        auto first = wide(result.value("first", ""));
        if (text.size() < std::size(out.ghost) && text.find_first_of(L"\r\n\t") == std::wstring::npos) {
            put(out.ghost, text);
            put(out.first, !first.empty() && text.find(first) == 0 ? first : text);
        }
    }

private:
    // A blocking reader on our private pipe wakes the inference thread as soon
    // as a message arrives. Polling with short sleeps costs a Windows timer
    // tick per response and can postpone a hot cached result by two frames.
    void receive() {
        std::string buffer;
        char bytes[4096];
        DWORD count = 0;
        try {
            while (ReadFile(output_.get(), bytes, sizeof(bytes), &count, nullptr) && count) {
                buffer.append(bytes, count);
                for (;;) {
                    auto end = buffer.find('\n');
                    if (end == std::string::npos) break;
                    if (end > 8192) throw std::runtime_error("Oversized reply");
                    auto line = buffer.substr(0, end);
                    buffer.erase(0, end + 1);
                    {
                        std::lock_guard lock(mutex_);
                        if (lines_.size() >= 32) lines_.pop_front();
                        lines_.push_back(std::move(line));
                    }
                    wake_.notify_one();
                }
                if (buffer.size() > 8192) break;
            }
        } catch (...) {}
        {
            std::lock_guard lock(mutex_);
            eof_ = true;
        }
        wake_.notify_one();
    }

    json read(DWORD timeout, const std::atomic_bool& stop,
              const std::shared_ptr<Prediction>* job = nullptr) {
        auto deadline = GetTickCount64() + timeout;
        while (!stop && GetTickCount64() < deadline) {
            std::unique_lock lock(mutex_);
            wake_.wait_for(lock, 80ms, [&] {
                return !lines_.empty() || stop || eof_ || (job && (*job)->superseded);
            });
            if (job && (job->use_count() == 1 || (*job)->superseded)) return nullptr;
            if (!lines_.empty()) {
                auto line = std::move(lines_.front());
                lines_.pop_front();
                lock.unlock();
                if (settingsVersion(config_) != version_) break;
                return json::parse(line);
            }
            if (eof_) break;
            lock.unlock();
            if (settingsVersion(config_) != version_) break;
        }
        throw std::runtime_error("Worker did not respond");
    }

    Handle process_, input_, output_, job_;
    const fs::path& config_;
    uint64_t version_;
    std::mutex& mutex_;
    std::condition_variable& wake_;
    std::deque<std::string> lines_;
    std::thread reader_;
    bool eof_ = false;
};
}  // namespace

void Prediction::notify() const {
    if (!clientPid || !context.key || superseded) return;
    const auto window = static_cast<HWND>(UlongToHandle(context.key));
    DWORD owner = 0;
    if (window == HWND_BROADCAST || !GetWindowThreadProcessId(window, &owner) || owner != clientPid) return;
    // The TSF timer remains a fallback for lost notifications, old clients,
    // a busy editor, and the deadline that freezes a late candidate order.
    if (auto message = predictionMessage()) PostMessageW(window, message, context.revision, 0);
}

AiQueue::AiQueue() : version_(settingsVersion(config_)) {
    auto settings = loadSettings(config_);
    status_ = settings.mode ? AiStatus::loading : AiStatus::off;
    rerank_ = settings.mode && settings.rerank;
    thread_ = std::thread([this] { run(); });
}

AiStatus AiQueue::status() const {
    // A changed preference invalidates consent for the old model immediately,
    // even if its worker is still starting up or decoding a previous request.
    return settingsVersion(config_) == version_ ? status_.load() : AiStatus::off;
}

AiQueue::~AiQueue() {
    stop_ = true;
    wake_.notify_all();
    thread_.join();
}

void AiQueue::submit(const std::shared_ptr<Prediction>& job) {
    std::lock_guard lock(mutex_);
    job->settings = version_;
    job->ranking = rerank_ && job->pinyin.size() >= 2 && job->result.count > 1 &&
                   (job->context.prefix[0] || job->context.suffix[0]);
    if (auto old = latest_.lock()) old->complete = true;
    if (auto old = active_.lock()) old->superseded = true;
    latest_ = job;
    wake_.notify_one();
}

void AiQueue::run() try {
    std::unique_ptr<Worker> worker;
    uint64_t revision = version_, id = 0;
    ULONGLONG lastUsed = 0;
    while (!stop_) {
        auto current = settingsVersion(config_);
        if (current != revision) {
            revision = current;
            auto settings = loadSettings(config_);
            status_ = settings.mode ? AiStatus::loading : AiStatus::off;
            rerank_ = settings.mode && settings.rerank;
            version_ = revision;
            worker.reset();
        }
        std::shared_ptr<Prediction> job;
        {
            std::unique_lock lock(mutex_);
            wake_.wait_for(lock, 300ms, [&] { return stop_ || !latest_.expired(); });
            job = latest_.lock();
            active_ = job;
            latest_.reset();
        }
        if (stop_) break;
        if (settingsVersion(config_) != revision || (job && job->settings != revision)) {
            if (job) job->complete = true;
            continue;
        }
        if (worker && !job && GetTickCount64() - lastUsed > 900000) {
            worker.reset();
            status_ = AiStatus::loading;
        }
        if (!job) continue;
        try {
            if (status_ == AiStatus::loading) {
                worker = std::make_unique<Worker>(config_, revision, mutex_, wake_);
                if (!worker->start(stop_, cuda_)) throw std::runtime_error("Model failed to load");
                status_ = AiStatus::ready;
                lastUsed = GetTickCount64();
            }
            // Only answer a still-attached, current request. No text is retained by the queue.
            if (worker && job.use_count() > 1 && !job->superseded && settingsVersion(config_) == revision) {
                worker->predict(job, ++id, stop_);
                lastUsed = GetTickCount64();
            }
        } catch (...) {
            status_ = AiStatus::failed;
            worker.reset();
        }
        job->complete = true;
        job->notify();
    }
} catch (...) {
    status_ = AiStatus::failed;
}
}  // namespace yxw
