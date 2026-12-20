#pragma once
#include <stdbool.h>
#include <stdint.h>

typedef uintptr_t RimeSessionId;

typedef struct rime_candidate_t {
  char *text;
  char *comment;
  void *reserved;
} RimeCandidate;

typedef struct rime_candidate_list_iterator_t {
  void *ptr;
  int index;
  RimeCandidate candidate;
} RimeCandidateListIterator;

typedef struct rime_api_stdbool_t {
  bool (*candidate_list_from_index)(RimeSessionId session_id, RimeCandidateListIterator *iterator, int index);
  bool (*candidate_list_next)(RimeCandidateListIterator *iterator);
  void (*candidate_list_end)(RimeCandidateListIterator *iterator);
} RimeApi_stdbool;
