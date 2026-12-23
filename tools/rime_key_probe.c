// One process per synthetic sequence. The caller provides fresh Rime directories.
#include <rime_api.h>
#include <stdio.h>
#include <string.h>

static int replay(RimeApi *api, RimeSessionId id) {
    char schema[128] = {0};
    if (!id || !api->get_current_schema(id, schema, sizeof(schema)) ||
        strcmp(schema, "rime_ice") || !api->find_module("lua")) return 2;
    api->set_option(id, "ascii_mode", False);
    api->set_option(id, "_linear", True);
    api->set_option(id, "soft_cursor", False);
    int key;
    while ((key = getchar()) >= 'a' && key <= 'z')
        if (!api->process_key(id, key, 0)) return 3;
    if (key == EOF) key = ' ';
    else if (key < '1' || key > '9' || getchar() != EOF) return 3;

    // Preserve menu order for digit selection. Commit preview can differ
    // from the first candidate, e.g. when only part of the input is matched.
    RIME_STRUCT(RimeContext, ctx);
    if (!api->get_context(id, &ctx)) return 4;
    if (key != ' ' && key - '0' > ctx.menu.num_candidates) {
        api->free_context(&ctx);
        return 6;
    }
    printf("%s%c", ctx.commit_text_preview ? ctx.commit_text_preview : "", 0);
    for (int i = 0; i < ctx.menu.num_candidates && i < 9; ++i)
        printf("%s%c", ctx.menu.candidates[i].text, 0);
    api->free_context(&ctx);

    Bool handled = api->process_key(id, key, 0);
    if (key != ' ' && !handled) return 6;
    const char *remaining = api->get_input(id);
    if (!remaining) return 5;
    Bool partial = *remaining != 0;
    printf("%d%c", partial, 0);
    // Rime accumulates committed text until get_commit drains it. Never force
    // commit_composition here: Space or a digit can select only part of the input.
    RIME_STRUCT(RimeCommit, commit);
    if (api->get_commit(id, &commit)) {
        if (handled && !partial) fputs(commit.text, stdout);
        api->free_commit(&commit);
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 3) return 1;
    RimeApi *api = rime_get_api();
    RIME_STRUCT(RimeTraits, traits);
    traits.shared_data_dir = argv[1];
    traits.user_data_dir = argv[2];
    traits.app_name = "rime.youxiawen_probe";
    traits.log_dir = "";
    traits.min_log_level = 2;
    api->setup(&traits);
    api->initialize(NULL);
    RimeSessionId id = api->create_session();
    int result = replay(api, id);
    if (id) api->destroy_session(id);
    api->finalize();
    return result;
}
