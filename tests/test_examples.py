from examples.portable import main


async def test_two_visitors_share_the_greeter_but_have_separate_identities(capsys):
    await main()
    assert capsys.readouterr().out.splitlines() == ["Hello, Ada!", "Hello, Max!"]
