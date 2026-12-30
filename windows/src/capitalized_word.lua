-- Keep the literal spelling ahead of dictionary expansions and partial matches.
-- Rime's uniquifier removes a duplicate if the dictionary already has the word.
return function(input, segment)
    if segment.start ~= 0 or not input:match("^[A-Z][A-Za-z]*$") then return end
    local word = Candidate("literal", segment.start, segment._end, input, "")
    word.quality = 1000
    yield(word)
end
