from stream_drain.sweep import in_vault, normalize, safe_name


def test_tidied_note_matches_spoken_webhook_copy():
    spoken = normalize("All right, so mental note, double and triple check whenever you're talking to Ted about lunch plans.")
    assert in_vault("Mental note, double and triple check whenever you're talking to Ted about lunch plans.", {spoken})


def test_unrelated_note_is_missing():
    assert not in_vault("Let's plan Nora's birthday party on Saturday.", {normalize("Remind me to call the dentist.")})


def test_list_title_is_a_safe_file_name():
    assert safe_name("Kids: school/sports") == "Kids- school-sports"
