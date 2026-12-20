// Compile the public schemas in a clean staging directory. Never point this
// tool at a user's profile. Nothing from the deployment workspace is shipped
// except the allowlisted build products in prepare.py.
#include <rime_api.h>
#include <unistd.h>

int main(int argc, char **argv) {
  if (argc != 3 || chdir(argv[1]) != 0) return 2;
  RimeApi *api = rime_get_api();
  RIME_STRUCT(RimeTraits, traits);
  traits.shared_data_dir = argv[1];
  traits.user_data_dir = argv[2];
  traits.app_name = "rime.bluerows.build";
  traits.log_dir = "";
  traits.min_log_level = 2;
  api->setup(&traits);
  api->initialize(NULL);
  api->deployer_initialize(NULL);
  int ok = api->deploy() && api->deploy_config_file("squirrel.yaml", "config_version");
  api->finalize();
  return ok ? 0 : 1;
}
